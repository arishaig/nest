"""Library-wide Sonarr/Radarr views and the remux-replacement workflow.

Everything here is bounded on purpose: each tool returns a summary block plus a top-N
list, never the whole library, so a 130-series or 50-movie answer stays small.
"""
import httpx
from mcp.server.mcpserver import MCPServer

from nest_mcp.tools.arr import _arr_client, _est_mbps

_GB = 1024**3
_MAX_LIMIT = 100
# Rejections that only say "this is worse than / not wanted by the movie's CURRENT profile". They do not
# apply when we are deliberately moving to another profile, so radarr_replace_plan ignores them.
_PROFILE_REJECTIONS = ("upgrade", "profile", "cutoff", "quality", "existing file", "custom format score")


# ── profile helpers ──────────────────────────────────────────────────────────

def _ranked_qualities(profile: dict) -> list[dict]:
    """Profile items as [{name, id, allowed, members, rank}], lowest rank first (the API order).

    A group counts as one rank; its members share it."""
    out = []
    for rank, it in enumerate(profile.get("items") or []):
        q = it.get("quality")
        members = [m["quality"]["name"] for m in (it.get("items") or []) if m.get("quality")] or ([q["name"]] if q else [])
        out.append({
            "name": (q or {}).get("name") or it.get("name", ""),
            "id": (q or {}).get("id") if q else it.get("id"),
            "allowed": bool(it.get("allowed")), "members": members, "rank": rank,
        })
    return out


def _allowed_names(profile: dict) -> set[str]:
    return {m for r in _ranked_qualities(profile) if r["allowed"] for m in r["members"]}


def _view_profile(profile: dict) -> dict:
    ranked = _ranked_qualities(profile)
    cutoff = next((r for r in ranked if r["id"] == profile.get("cutoff")), None)
    below = [r for r in ranked if cutoff and r["rank"] < cutoff["rank"]]
    return {
        "id": profile.get("id"), "name": profile.get("name", ""),
        "upgrade_allowed": profile.get("upgradeAllowed", False),
        "cutoff": cutoff["name"] if cutoff else profile.get("cutoff"),
        "min_format_score": profile.get("minFormatScore", 0), "cutoff_format_score": profile.get("cutoffFormatScore", 0),
        "allowed_best_first": [r["name"] for r in reversed(ranked) if r["allowed"]],
        "disallowed": [r["name"] for r in reversed(ranked) if not r["allowed"]],
        # Files of these qualities are "cutoff not met", so Radarr/Sonarr keeps upgrading them on its own.
        "allowed_below_cutoff": [r["name"] for r in reversed(below) if r["allowed"]],
        # Cutoff-not-met is decided by RANK, not by the allowed flag: a file of one of these qualities (e.g. a
        # Remux ranked under the Bluray cutoff) still counts as an upgrade target, so the app replaces it on its own.
        "disallowed_below_cutoff": [r["name"] for r in reversed(below) if not r["allowed"]],
        "scores": {f["name"]: f["score"] for f in (profile.get("formatItems") or []) if f.get("score")},
    }


async def _profiles(client) -> list[dict]:
    resp = await client.get("/api/v3/qualityprofile")
    resp.raise_for_status()
    return resp.json()


def _pick(profiles: list[dict], ref: str) -> dict:
    ref = str(ref).strip()
    hit = next((p for p in profiles if str(p.get("id")) == ref or (p.get("name") or "").lower() == ref.lower()), None)
    if not hit:
        raise ValueError(f"unknown quality profile {ref!r}; known: {[(p['id'], p.get('name')) for p in profiles]}")
    return hit


def _bucket(d: dict, key: str, gb: float) -> None:
    b = d.setdefault(key, {"count": 0, "gb": 0.0})
    b["count"] += 1
    b["gb"] = round(b["gb"] + gb, 1)


def _clamp(limit: int) -> int:
    return max(1, min(limit, _MAX_LIMIT))


def register(mcp: MCPServer) -> None:

    @mcp.tool()
    async def arr_profile_diff(service: str, profile: str, compare_to: str = "") -> dict:
        """Live view of a Sonarr/Radarr quality profile (`service` sonarr or radarr; `profile` = id or name): allowed qualities best first, disallowed ones, the cutoff, whether upgrades are on, `allowed_below_cutoff` and `disallowed_below_cutoff` (files of those qualities are ranked under the cutoff, so the app treats a better release as an upgrade and replaces them by itself, even a disallowed quality such as Remux; check this before moving movies to a profile) and every non-zero custom-format score. With `compare_to` (another id or name) it also lists what differs. Use it to confirm a Recyclarr change really landed (it reads the app, not git) and before moving movies to a profile that ranks their current files below its cutoff. Read-only."""
        if service not in ("sonarr", "radarr"):
            raise ValueError("service must be sonarr or radarr")
        async with _arr_client(service) as client:
            profiles = await _profiles(client)
        a = _pick(profiles, profile)
        out = {"service": service, "profile": _view_profile(a)}
        if compare_to:
            b = _pick(profiles, compare_to)
            va, vb = _view_profile(a), _view_profile(b)
            sa, sb = set(va["allowed_best_first"]), set(vb["allowed_best_first"])
            out["compare_to"] = vb
            out["diff"] = {
                "allowed_only_in_profile": sorted(sa - sb), "allowed_only_in_compare_to": sorted(sb - sa),
                "cutoff": [va["cutoff"], vb["cutoff"]],
                "score_differences": {
                    n: [va["scores"].get(n, 0), vb["scores"].get(n, 0)]
                    for n in sorted(set(va["scores"]) | set(vb["scores"])) if va["scores"].get(n, 0) != vb["scores"].get(n, 0)
                },
            }
        return out

    @mcp.tool()
    async def radarr_library_report(limit: int = 25, only_flagged: bool = False, assumed_target_gb: float = 15.0) -> dict:
        """Where Radarr's disk space goes, bounded: totals by quality profile and by file quality, the `limit` largest files (max 100), and the movies whose file quality their own profile does not allow (`flagged`, e.g. remuxes after a move to a no-remux profile). `est_savings_gb` is rough: flagged size minus `assumed_target_gb` (default 15) per flagged movie. only_flagged=True lists just those. Read-only."""
        limit = _clamp(limit)
        async with _arr_client("radarr", timeout=30.0) as client:
            profiles = await _profiles(client)
            resp = await client.get("/api/v3/movie")
            resp.raise_for_status()
        by_id = {p["id"]: p for p in profiles}
        allowed = {pid: _allowed_names(p) for pid, p in by_id.items()}
        rows, by_profile, by_quality = [], {}, {}
        for m in resp.json():
            f = m.get("movieFile")
            if not f:
                continue
            gb = (f.get("size") or 0) / _GB
            q = ((f.get("quality") or {}).get("quality") or {}).get("name", "")
            pname = (by_id.get(m.get("qualityProfileId")) or {}).get("name", str(m.get("qualityProfileId")))
            flagged = q not in allowed.get(m.get("qualityProfileId"), {q})
            _bucket(by_profile, pname, gb)
            _bucket(by_quality, q, gb)
            rows.append({"movie_id": m.get("id"), "title": m.get("title", ""), "year": m.get("year"), "profile": pname,
                         "quality": q, "size_gb": round(gb, 1), "flagged": flagged})
        flagged = [r for r in rows if r["flagged"]]
        flagged_gb = sum(r["size_gb"] for r in flagged)
        shown = sorted(flagged if only_flagged else rows, key=lambda r: -r["size_gb"])
        return {
            "summary": {"movies_with_file": len(rows), "total_gb": round(sum(r["size_gb"] for r in rows), 1),
                        "by_profile": by_profile, "by_quality": by_quality,
                        "flagged": len(flagged), "flagged_gb": round(flagged_gb, 1),
                        "est_savings_gb": round(max(0.0, flagged_gb - len(flagged) * assumed_target_gb), 1)},
            "largest": shown[:limit], "truncated": len(shown) > limit,
        }

    @mcp.tool()
    async def sonarr_library_report(limit: int = 25, detail_top: int = 5, heavy_gb_per_episode: float = 4.0) -> dict:
        """Where Sonarr's disk space goes, bounded: totals by quality profile, the `limit` largest series (max 100) with GB per episode, `heavy` = series averaging more than `heavy_gb_per_episode`, and the file-quality mix of the `detail_top` biggest series only (default 5, max 15: one request each). Totals come from the series list, so this is one cheap call plus `detail_top` more. Read-only."""
        limit, detail_top = _clamp(limit), max(0, min(detail_top, 15))
        async with _arr_client("sonarr", timeout=60.0) as client:
            profiles = await _profiles(client)
            resp = await client.get("/api/v3/series")
            resp.raise_for_status()
            names = {p["id"]: p.get("name", "") for p in profiles}
            rows, by_profile = [], {}
            for s in resp.json():
                st = s.get("statistics") or {}
                gb = (st.get("sizeOnDisk") or 0) / _GB
                files = st.get("episodeFileCount") or 0
                pname = names.get(s.get("qualityProfileId"), str(s.get("qualityProfileId")))
                _bucket(by_profile, pname, gb)
                rows.append({"series_id": s.get("id"), "title": s.get("title", ""), "year": s.get("year"), "profile": pname,
                             "episodes": files, "size_gb": round(gb, 1), "gb_per_episode": round(gb / files, 2) if files else None})
            rows.sort(key=lambda r: -r["size_gb"])
            for r in rows[:detail_top]:
                ef = await client.get("/api/v3/episodefile", params={"seriesId": r["series_id"]})
                if ef.is_success:
                    mix: dict = {}
                    for f in ef.json():
                        _bucket(mix, ((f.get("quality") or {}).get("quality") or {}).get("name", ""), (f.get("size") or 0) / _GB)
                    r["quality_mix"] = mix
        heavy = [r for r in rows if r["gb_per_episode"] and r["gb_per_episode"] > heavy_gb_per_episode]
        return {
            "summary": {"series": len(rows), "total_gb": round(sum(r["size_gb"] for r in rows), 1), "by_profile": by_profile,
                        "heavy_series": len(heavy), "heavy_gb": round(sum(r["size_gb"] for r in heavy), 1)},
            "largest": rows[:limit], "heavy": heavy[:limit], "truncated": len(rows) > limit,
        }

    @mcp.tool()
    async def radarr_replace_plan(movie_id: int, target_profile_id: int, limit: int = 10, timeout_s: int = 120) -> dict:
        """Stage 1 of replacing a movie's file with a lighter one (read-only, nothing is grabbed): runs Radarr's interactive search, then re-scores every release against the TARGET profile (Radarr can only score against the movie's current one): drops releases whose quality the target disallows, applies the target's custom-format scores and minimum score, and ignores rejections that only mean 'worse than the current profile/file'. Returns the best `limit` candidates with size, est_mbps, `savings_gb` against the current file, and `guid` + `indexer_id` for radarr_grab; also the current file and Radarr's recycle-bin setting (a replaced remux goes there, so check its path is not on the NVMe pool). Next: radarr_grab, then radarr_replace_finish."""
        limit = _clamp(limit)
        timeout_s = max(10, min(timeout_s, 600))
        try:
            async with _arr_client("radarr", timeout=float(timeout_s)) as client:
                movie = await client.get(f"/api/v3/movie/{movie_id}")
                movie.raise_for_status()
                md = movie.json()
                target = _pick(await _profiles(client), str(target_profile_id))
                rel = await client.get("/api/v3/release", params={"movieId": movie_id})
                rel.raise_for_status()
                recycle = {}
                mm = await client.get("/api/v3/config/mediamanagement")
                if mm.is_success:
                    recycle = {"path": mm.json().get("recycleBin") or "", "cleanup_days": mm.json().get("recycleBinCleanupDays")}
        except httpx.TimeoutException:
            return {"error": f"Radarr did not answer the search within {timeout_s}s; check arr_health(radarr) and prowlarr_health."}
        allowed = _allowed_names(target)
        rank = {m: r["rank"] for r in _ranked_qualities(target) for m in r["members"]}
        scores = {f["format"]: f["score"] for f in (target.get("formatItems") or [])}
        min_score = target.get("minFormatScore", 0)
        runtime = int(md.get("runtime") or 0)
        cur = md.get("movieFile") or {}
        cur_gb = (cur.get("size") or 0) / _GB
        cands = []
        for r in rel.json():
            qname = ((r.get("quality") or {}).get("quality") or {}).get("name", "")
            score = sum(scores.get(c.get("id"), 0) for c in (r.get("customFormats") or []))
            blocking = [x for x in (r.get("rejections") or []) if not any(w in x.lower() for w in _PROFILE_REJECTIONS)]
            viable = qname in allowed and score >= min_score and not blocking
            size = r.get("size") or 0
            cands.append({
                "title": r.get("title", ""), "quality": qname, "size_gb": round(size / _GB, 1),
                "est_mbps": _est_mbps(size, runtime), "target_score": score, "viable": viable,
                "blocking_rejections": blocking, "savings_gb": round(cur_gb - size / _GB, 1) if cur_gb else None,
                "seeders": r.get("seeders"), "age_days": r.get("age"), "guid": r.get("guid", ""), "indexer_id": r.get("indexerId"),
                "custom_formats": [c.get("name", "") for c in (r.get("customFormats") or [])],
                "_k": (viable, rank.get(qname, -1), score, r.get("seeders") or 0),
            })
        cands.sort(key=lambda c: c["_k"], reverse=True)
        for c in cands:
            del c["_k"]
        viable_n = sum(1 for c in cands if c["viable"])
        out = {
            "movie": f"{md.get('title')} ({md.get('year')})", "target_profile": target.get("name"),
            "current": {"quality": ((cur.get("quality") or {}).get("quality") or {}).get("name", ""), "size_gb": round(cur_gb, 1),
                        "profile_id": md.get("qualityProfileId")},
            "recycle_bin": recycle, "releases_found": len(cands), "viable": viable_n, "candidates": cands[:limit],
            "next": "radarr_grab(guid, indexer_id) for a viable candidate, then radarr_replace_finish(movie_id)",
        }
        if not viable_n:
            out["warning"] = "No release fits the target profile: replacing this file now would leave the movie with nothing better. Keep the current file."
        if not recycle.get("path"):
            out["recycle_warning"] = "Radarr has no recycle bin set: replaced files are deleted outright, with no way back."
        return out

    @mcp.tool()
    async def radarr_replace_finish(movie_id: int, apply: bool = False) -> dict:
        """[DESTRUCTIVE when apply=True] Stage 3 of a deliberate downgrade: after radarr_grab and the download finishing, Radarr leaves the file in its queue as 'Not an upgrade'. This finds that queue item for the movie and imports it (force, upgrade rejections only; any other rejection such as sample or unknown movie is never forced), replacing the current file; the old file goes to Radarr's recycle bin. apply=False (default) shows what would be imported and why it was held. If the download is still running it says so. Run jellyfin_refresh afterwards. Confirm with the user before apply=True."""
        async with _arr_client("radarr", timeout=120.0) as client:
            q = await client.get("/api/v3/queue", params={"page": 1, "pageSize": 200})
            q.raise_for_status()
            mine = [r for r in q.json().get("records", []) if r.get("movieId") == movie_id]
            if not mine:
                return {"applied": False, "note": "Nothing in Radarr's queue for this movie: grab a release first, or the import already happened (check arr_history)."}
            pending = [r for r in mine if r.get("downloadId") and (r.get("sizeleft") or 0) == 0
                       and r.get("trackedDownloadState") in ("importPending", "importBlocked", "importFailed", "downloading")]
            if not pending:
                return {"applied": False, "waiting": [{"title": r.get("title", ""), "status": r.get("status", ""),
                                                       "state": r.get("trackedDownloadState", ""), "mb_left": round((r.get("sizeleft") or 0) / 1024**2)} for r in mine],
                        "note": "The download is not finished yet; check sabnzbd_queue / sabnzbd_wait."}
            item = pending[0]
            mi = await client.get("/api/v3/manualimport", params={"downloadId": item["downloadId"], "movieId": movie_id, "filterExistingFiles": "false"})
            mi.raise_for_status()
            cands = mi.json()
            rows = [{
                "path": c.get("path", ""), "size_gb": round((c.get("size") or 0) / _GB, 1),
                "quality": ((c.get("quality") or {}).get("quality") or {}).get("name", ""),
                "rejections": [r.get("reason", "") for r in (c.get("rejections") or [])],
            } for c in cands]
            ok = [c for c in cands if all("upgrade" in (r.get("reason", "")).lower() for r in (c.get("rejections") or []))]
            out = {"queue_title": item.get("title", ""), "candidates": rows, "importable": len(ok), "applied": False}
            if not ok:
                return {**out, "error": "Every candidate has a rejection that is not an upgrade check; nothing will be forced."}
            if not apply:
                return out
            files = [{k: v for k, v in {
                "path": c.get("path"), "movieId": movie_id, "quality": c.get("quality"), "languages": c.get("languages"),
                "releaseGroup": c.get("releaseGroup"), "downloadId": c.get("downloadId"), "indexerFlags": c.get("indexerFlags"),
            }.items() if v is not None} for c in ok]
            cmd = await client.post("/api/v3/command", json={"name": "ManualImport", "importMode": "move", "files": files})
            cmd.raise_for_status()
            return {**out, "applied": True, "command_id": cmd.json().get("id"), "next": "jellyfin_refresh, then radarr_library_report to confirm"}
