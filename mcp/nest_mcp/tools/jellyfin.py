import asyncio
from urllib.parse import urlsplit

from mcp.server.mcpserver import MCPServer
from nest_mcp import config
from nest_mcp.http_client import make_client


def _headers() -> dict:
    # Jellyfin 12 disables the legacy X-Emby-Token header by default.
    return {"Authorization": f'MediaBrowser Token="{config.jellyfin.key}"'}


# Audio the Tizen/webOS/Android TV decoders commonly cannot play, so Jellyfin has to convert it.
_RISKY_AUDIO = ("dts", "truehd", "mlp")
# Bitmap subtitles cannot be sent as text: selecting one forces a burn-in video transcode.
_BITMAP_SUBS = ("pgssub", "pgs", "dvdsub", "dvbsub", "vobsub", "hdmv_pgs_subtitle", "dvd_subtitle")


def _mbps(bits) -> float | None:
    return round(bits / 1_000_000, 1) if bits else None


def _source_view(src: dict) -> dict:
    """One Jellyfin MediaSource (one file/version) with its streams and playback-risk flags."""
    video, audio, subs = [], [], []
    for st in src.get("MediaStreams", []):
        kind, codec = st.get("Type"), (st.get("Codec") or "").lower()
        if kind == "Video":
            video.append({
                "codec": codec, "profile": st.get("Profile", ""),
                "resolution": f"{st.get('Width')}x{st.get('Height')}",
                "range": st.get("VideoRangeType") or st.get("VideoRange", ""),
                "fps": st.get("RealFrameRate") or st.get("AverageFrameRate"),
                "bitrate_mbps": _mbps(st.get("BitRate")),
            })
        elif kind == "Audio":
            risky = any(codec.startswith(c) for c in _RISKY_AUDIO)
            audio.append({
                "codec": codec, "profile": st.get("Profile", ""), "channels": st.get("Channels"),
                "language": st.get("Language", ""), "default": st.get("IsDefault", False),
                "title": st.get("DisplayTitle", ""),
                "note": "likely to be converted on many TVs" if risky else "",
            })
        elif kind == "Subtitle":
            bitmap = codec in _BITMAP_SUBS
            subs.append({
                "codec": codec, "language": st.get("Language", ""), "forced": st.get("IsForced", False),
                "external": st.get("IsExternal", False), "text": st.get("IsTextSubtitleStream", not bitmap),
                "note": "forces a burn-in transcode if selected" if bitmap else "",
            })
    ticks = src.get("RunTimeTicks") or 0
    return {
        "source_id": src.get("Id", ""), "name": src.get("Name", ""), "path": src.get("Path", ""),
        "container": src.get("Container", ""),
        "size_gb": round((src.get("Size") or 0) / 1024**3, 2),
        "bitrate_mbps": _mbps(src.get("Bitrate")),
        "runtime_min": round(ticks / 600_000_000) if ticks else None,
        "video": video, "audio": audio, "subtitles": subs,
    }


def _transcode_view(t: dict | None) -> dict | None:
    if not t:
        return None
    return {
        "video_codec": t.get("VideoCodec", ""), "audio_codec": t.get("AudioCodec", ""),
        "video_direct": t.get("IsVideoDirect"), "audio_direct": t.get("IsAudioDirect"),
        "container": t.get("Container", ""), "bitrate_mbps": _mbps(t.get("Bitrate")),
        "hw_accel": t.get("HardwareAccelerationType", ""), "reasons": t.get("TranscodeReasons") or [],
    }


def register(mcp: MCPServer) -> None:

    @mcp.tool()
    async def jellyfin_media_info(item_id: str = "", search: str = "", year: int = 0) -> list[dict]:
        """What is really in a movie's file(s): one entry per media source (version) with path, container, size, overall bitrate, runtime, and per-stream details: video codec/profile/resolution/HDR range (SDR, HDR10, DV...), audio codec/channels/profile (DTS and TrueHD flagged as likely converted on many TVs) and subtitles (PGS/VobSub flagged as forcing a burn-in transcode). Find by `item_id`, or by title `search` (+ optional `year`). A movie with two versions shows two sources. Read-only."""
        if not item_id and not search:
            raise ValueError("Pass item_id or search")
        params = {
            "IncludeItemTypes": "Movie,Episode", "Recursive": "true",
            "Fields": "MediaSources,MediaStreams,Path,ProductionYear", "Limit": 10,
        }
        if item_id:
            params["Ids"] = item_id
        else:
            params["searchTerm"] = search
        async with make_client(config.jellyfin.url, headers=_headers()) as client:
            resp = await client.get("/Items", params=params)
            resp.raise_for_status()
            items = resp.json().get("Items", [])
        if year:
            items = [i for i in items if i.get("ProductionYear") == year]
        return [
            {
                "id": i.get("Id"), "name": i.get("Name"), "year": i.get("ProductionYear"), "type": i.get("Type"),
                "sources": [_source_view(src) for src in i.get("MediaSources", [])],
            }
            for i in items
        ]

    async def _scan_sources(kind: str) -> tuple[list[dict], int]:
        """Every Movie or Episode with its MediaSources, paged 500 at a time. Returns (items, total in Jellyfin) so a short scan is visible."""
        items: list[dict] = []
        total = 0
        async with make_client(config.jellyfin.url, headers=_headers(), timeout=120.0) as client:
            while True:
                resp = await client.get("/Items", params={
                    "IncludeItemTypes": kind, "Recursive": "true", "Fields": "MediaSources,MediaStreams,Path,ProductionYear",
                    "StartIndex": len(items), "Limit": 500})
                resp.raise_for_status()
                body = resp.json()
                page = body.get("Items", [])
                total = body.get("TotalRecordCount", len(items) + len(page))
                items += page
                if not page or len(items) >= total or len(items) >= 20000:
                    return items, total

    @mcp.tool()
    async def media_dedupe_report(kind: str = "Movie", limit: int = 25) -> dict:
        """Titles Jellyfin holds more than one file for (`kind` Movie or Episode): name, year and every file's name, container and size, biggest first, plus how many GB the extra versions take. Radarr/Sonarr track one file per title, so extra versions (a remux next to an x265 copy) show up here. Only versions Jellyfin groups under one item are found: a second file with a scene-style name appears as its own item and is missed. `scanned` vs `total_in_jellyfin` shows whether the scan was complete. Read-only; bounded to `limit` (max 100)."""
        if kind not in ("Movie", "Episode"):
            raise ValueError("kind must be Movie or Episode")
        limit = max(1, min(limit, 100))
        dupes = []
        scanned, total_items = await _scan_sources(kind)
        for i in scanned:
            srcs = i.get("MediaSources") or []
            if len(srcs) < 2:
                continue
            files = sorted(({"file": (s.get("Path") or "").rsplit("/", 1)[-1], "container": s.get("Container", ""),
                             "size_gb": round((s.get("Size") or 0) / 1024**3, 1)} for s in srcs), key=lambda f: -f["size_gb"])
            dupes.append({"name": i.get("Name"), "year": i.get("ProductionYear"), "versions": len(srcs), "files": files,
                          "extra_gb": round(sum(f["size_gb"] for f in files[1:]), 1)})
        dupes.sort(key=lambda d: -d["extra_gb"])
        return {"scanned": len(scanned), "total_in_jellyfin": total_items, "titles_with_extra_versions": len(dupes), "extra_gb_total": round(sum(d["extra_gb"] for d in dupes), 1),
                "items": dupes[:limit], "truncated": len(dupes) > limit}

    @mcp.tool()
    async def jellyfin_library_media_report(kind: str = "Movie", flag: str = "", limit: int = 25) -> dict:
        """Codec/HDR audit of the whole Jellyfin library without checking titles one by one (`kind` Movie or Episode). Summary counts by video codec, resolution and HDR range, then the files matching `flag`, largest first, up to `limit` (max 100): `dv5` (Dolby Vision profile 5, which the Google TV Streamer cannot decode), `risky_audio` (only DTS/TrueHD tracks, no AAC/AC3/EAC3 track, so many TVs convert), `bitmap_subs` (PGS/VobSub subtitles force a burn-in transcode if selected), or empty for just the summary. Read-only."""
        if kind not in ("Movie", "Episode"):
            raise ValueError("kind must be Movie or Episode")
        if flag not in ("", "dv5", "risky_audio", "bitmap_subs"):
            raise ValueError("flag must be '', dv5, risky_audio or bitmap_subs")
        limit = max(1, min(limit, 100))
        codecs: dict = {}
        res: dict = {}
        rng: dict = {}
        hits = []
        total = 0
        scanned, total_items = await _scan_sources(kind)
        for i in scanned:
            for src in i.get("MediaSources") or []:
                total += 1
                streams = src.get("MediaStreams") or []
                vid = next((s for s in streams if s.get("Type") == "Video"), {})
                audio = [(s.get("Codec") or "").lower() for s in streams if s.get("Type") == "Audio"]
                subs = [(s.get("Codec") or "").lower() for s in streams if s.get("Type") == "Subtitle"]
                vrange = vid.get("VideoRangeType") or vid.get("VideoRange") or "unknown"
                h = vid.get("Height") or 0
                for d, k in ((codecs, (vid.get("Codec") or "unknown").lower()), (rng, vrange),
                             (res, "2160p" if h >= 2000 else "1080p" if h >= 1000 else "720p" if h >= 700 else "SD" if h else "unknown")):
                    d[k] = d.get(k, 0) + 1
                matched = (
                    (flag == "dv5" and (vid.get("DvProfile") == 5 or vrange == "DOVI"))
                    or (flag == "risky_audio" and audio and all(any(a.startswith(r) for r in _RISKY_AUDIO) for a in audio))
                    or (flag == "bitmap_subs" and any(s in _BITMAP_SUBS for s in subs))
                )
                if matched:
                    hits.append({"name": i.get("Name"), "year": i.get("ProductionYear"), "file": (src.get("Path") or "").rsplit("/", 1)[-1],
                                 "size_gb": round((src.get("Size") or 0) / 1024**3, 1), "range": vrange, "audio": sorted(set(audio))})
        hits.sort(key=lambda x: -x["size_gb"])
        return {"scanned": len(scanned), "total_in_jellyfin": total_items, "files": total, "by_video_codec": codecs, "by_resolution": res, "by_hdr_range": rng,
                "flag": flag, "flagged": len(hits), "items": hits[:limit], "truncated": len(hits) > limit}

    @mcp.tool()
    async def jellyfin_sessions() -> list[dict]:
        """List active Jellyfin playback sessions: who is watching what and their progress, on which client/device, with the play method (DirectPlay / DirectStream / Transcode) and, when transcoding, the video/audio codec, whether each stream is passed through, bitrate, hardware acceleration and the `reasons` (e.g. AudioCodecNotSupported, ContainerBitrateExceedsLimit): the "did it direct-play on that TV" check."""
        async with make_client(config.jellyfin.url, headers=_headers()) as client:
            resp = await client.get("/Sessions")
            resp.raise_for_status()
            sessions = resp.json()
            active = [s for s in sessions if s.get("NowPlayingItem")]
            return [
                {
                    "user": s.get("UserName", ""),
                    "client": s.get("Client", ""),
                    "device": s.get("DeviceName", ""),
                    "playing": s.get("NowPlayingItem", {}).get("Name", ""),
                    "type": s.get("NowPlayingItem", {}).get("Type", ""),
                    "series": s.get("NowPlayingItem", {}).get("SeriesName", ""),
                    "position_pct": round(
                        s.get("PlayState", {}).get("PositionTicks", 0) /
                        max(s.get("NowPlayingItem", {}).get("RunTimeTicks", 1), 1) * 100, 1
                    ),
                    "is_paused": s.get("PlayState", {}).get("IsPaused", False),
                    "transcoding": s.get("TranscodingInfo") is not None,
                    "client_version": s.get("ApplicationVersion", ""),
                    "play_method": s.get("PlayState", {}).get("PlayMethod", ""),
                    "transcode": _transcode_view(s.get("TranscodingInfo")),
                }
                for s in active
            ]

    @mcp.tool()
    async def jellyfin_library_stats() -> list[dict]:
        """Get item counts per Jellyfin library (movies, shows, episodes, music, etc.)."""
        async with make_client(config.jellyfin.url, headers=_headers()) as client:
            resp = await client.get("/Library/VirtualFolders")
            resp.raise_for_status()
            folders = resp.json()
            kinds = {"movie_count": "Movie", "series_count": "Series", "episode_count": "Episode",
                     "song_count": "Audio", "album_count": "MusicAlbum", "book_count": "Book"}

            async def count(parent: str, kind: str) -> int:
                # /Items/Counts ignores parentId (it is server-wide), so count each library's items directly.
                r = await client.get("/Items", params={
                    "ParentId": parent, "Recursive": "true", "IncludeItemTypes": kind, "Limit": 0,
                })
                return r.json().get("TotalRecordCount", 0) if r.is_success else 0

            result = []
            for folder in folders:
                counts = await asyncio.gather(*(count(folder.get("ItemId", ""), k) for k in kinds.values()))
                result.append({
                    "name": folder.get("Name", ""),
                    "type": folder.get("CollectionType", ""),
                    "locations": folder.get("Locations", []),
                    **dict(zip(kinds, counts)),
                })
            return result

    @mcp.tool()
    async def jellyfin_refresh(
        series: str = "", replace_metadata: bool = False,
        created_paths: list[str] | None = None, deleted_paths: list[str] | None = None,
    ) -> dict:
        """[DESTRUCTIVE] Ask Jellyfin to rescan. With no `series` it scans every library for new/changed/removed files (like the dashboard's Scan All Libraries). With a series title it deep-refreshes every series item with that exact title; replace_metadata=True discards its current metadata and re-identifies it from the folder name (use after renaming or moving a series folder). To tell Jellyfin about moved or renamed folders without a full scan, pass `created_paths` / `deleted_paths` (absolute paths as Jellyfin sees them, e.g. /data/media/tv/Show (1959)); it then scans just those paths, the way Sonarr's Jellyfin connection does. Returns immediately; the scan runs in the background. Confirm with the user first."""
        async with make_client(config.jellyfin.url, headers=_headers(), timeout=60.0) as client:
            if created_paths or deleted_paths:
                updates = [{"Path": p, "UpdateType": "Deleted"} for p in deleted_paths or []] + \
                    [{"Path": p, "UpdateType": "Created"} for p in created_paths or []]
                resp = await client.post("/Library/Media/Updated", json={"Updates": updates})
                resp.raise_for_status()
                return {"notified": updates}
            if not series:
                resp = await client.post("/Library/Refresh")
                resp.raise_for_status()
                return {"refreshing": "all libraries"}
            found = await client.get("/Items", params={"IncludeItemTypes": "Series", "Recursive": "true", "searchTerm": series})
            found.raise_for_status()
            hits = [i for i in found.json().get("Items", []) if (i.get("Name") or "").lower() == series.lower()]
            if not hits:
                raise ValueError(f"No Jellyfin series named {series!r}")
            for item in hits:
                resp = await client.post(f"/Items/{item['Id']}/Refresh", params={
                    "Recursive": "true", "MetadataRefreshMode": "FullRefresh", "ImageRefreshMode": "FullRefresh",
                    "ReplaceAllMetadata": str(replace_metadata).lower(), "ReplaceAllImages": "false",
                })
                resp.raise_for_status()
            return {"refreshing": [{"id": i["Id"], "name": i.get("Name"), "year": i.get("ProductionYear")} for i in hits],
                    "replace_metadata": replace_metadata}

    @mcp.tool()
    async def jellyfin_series(search: str = "", limit: int = 50) -> list[dict]:
        """List Jellyfin series with their item id, year, folder path, TVDB/TMDB ids. `search` filters by title. Use it to find the id jellyfin_identify needs, to see which folder a series really points at, or to spot duplicate/stale series."""
        async with make_client(config.jellyfin.url, headers=_headers()) as client:
            resp = await client.get("/Items", params={
                "IncludeItemTypes": "Series", "Recursive": "true", "searchTerm": search or None,
                "Fields": "Path,ProviderIds", "SortBy": "SortName", "Limit": limit,
            })
            resp.raise_for_status()
            return [
                {"id": i["Id"], "name": i.get("Name"), "year": i.get("ProductionYear"), "path": i.get("Path"),
                 "tvdb": (i.get("ProviderIds") or {}).get("Tvdb"), "tmdb": (i.get("ProviderIds") or {}).get("Tmdb")}
                for i in resp.json().get("Items", [])
            ]

    @mcp.tool()
    async def jellyfin_plugins() -> list[dict]:
        """List Jellyfin's installed plugins with version and status (Active, Disabled, Malfunctioned, NotSupported, Restart, ...). Read-only. Useful when a library scan or task misbehaves: plugins hook into scans, so a Malfunctioned or unexpected plugin is a suspect."""
        async with make_client(config.jellyfin.url, headers=_headers()) as client:
            resp = await client.get("/Plugins")
            resp.raise_for_status()
            return sorted(
                ({"name": p.get("Name"), "version": p.get("Version"), "status": p.get("Status"), "id": p.get("Id"),
                  "can_uninstall": p.get("CanUninstall")} for p in resp.json()),
                key=lambda p: (p["status"] == "Active", (p["name"] or "").lower()),
            )

    @mcp.tool()
    async def jellyfin_tasks(action: str = "list", task: str = "") -> list[dict] | dict:
        """Jellyfin scheduled tasks (library scan, metadata refresh, ...). action='list' shows each task with state (Idle/Running/Cancelling), progress and last result; 'start' / 'stop' [DESTRUCTIVE] act on the task whose name matches `task` exactly (case-insensitive). Library scans run one at a time, so a hung 'Scan Media Library' blocks every other scan: stop it, then start it again. Confirm with the user before start/stop."""
        async with make_client(config.jellyfin.url, headers=_headers()) as client:
            resp = await client.get("/ScheduledTasks")
            resp.raise_for_status()
            tasks = resp.json()
            if action == "list":
                return [
                    {"name": t.get("Name"), "id": t.get("Id"), "state": t.get("State"),
                     "progress_pct": t.get("CurrentProgressPercentage"),
                     "last_result": (t.get("LastExecutionResult") or {}).get("Status"),
                     "last_end": (t.get("LastExecutionResult") or {}).get("EndTimeUtc")}
                    for t in tasks
                ]
            if action not in ("start", "stop"):
                raise ValueError("action must be list, start or stop")
            hit = [t for t in tasks if (t.get("Name") or "").lower() == task.lower()]
            if not hit:
                raise ValueError(f"No Jellyfin task named {task!r}")
            if action == "start":
                r = await client.post(f"/ScheduledTasks/Running/{hit[0]['Id']}")
            else:
                r = await client.delete(f"/ScheduledTasks/Running/{hit[0]['Id']}")
            r.raise_for_status()
            return {"action": action, "task": hit[0]["Name"]}

    @mcp.tool()
    async def jellyfin_identify(
        series_id: str, search_name: str = "", search_year: int = 0, tvdb_id: str = "", tmdb_id: str = "",
        imdb_id: str = "", apply: bool = False,
    ) -> dict:
        """[DESTRUCTIVE when apply=True] Jellyfin's Identify for one series (find it with jellyfin_library_stats or jellyfin_refresh output; tunarr_search_programs shows the Jellyfin id as an identifier). With apply=False it searches the metadata providers and lists candidates (name, year, provider ids) so you can see what Jellyfin would match. With apply=True and one of `tvdb_id` / `tmdb_id` / `imdb_id` (providers differ by search: a candidate may carry only a TMDB id) it picks the candidate with that id and applies it, replacing the series' metadata and images; this is how to fix a series that Jellyfin matched to the wrong show (e.g. a 1959 series folder identified as the 2002 revival). `search_name`/`search_year` default to the series' current name and year. Confirm with the user first."""
        async with make_client(config.jellyfin.url, headers=_headers(), timeout=60.0) as client:
            item = await client.get("/Items", params={"Ids": series_id, "Fields": "ProviderIds"})
            item.raise_for_status()
            items = item.json().get("Items", [])
            if not items:
                raise ValueError(f"No Jellyfin item with id {series_id!r}")
            cur = items[0]
            info: dict = {"Name": search_name or cur.get("Name"), "ProviderIds": {}}
            if search_year or (not search_name and cur.get("ProductionYear")):
                info["Year"] = search_year or cur["ProductionYear"]
            wanted = {k: v for k, v in (("Tvdb", tvdb_id), ("Tmdb", tmdb_id), ("Imdb", imdb_id)) if v}
            resp = await client.post("/Items/RemoteSearch/Series", json={"SearchInfo": info, "ItemId": series_id})
            resp.raise_for_status()
            results = resp.json()
            rows = [{"name": r.get("Name"), "year": r.get("ProductionYear"), "provider_ids": r.get("ProviderIds", {}),
                     "overview": (r.get("Overview") or "")[:120]} for r in results]
            current = {"name": cur.get("Name"), "year": cur.get("ProductionYear"), "provider_ids": cur.get("ProviderIds", {})}
            if not apply:
                return {"current": current, "candidates": rows}
            if not wanted:
                raise ValueError("apply=True needs tvdb_id, tmdb_id or imdb_id to choose a candidate")
            match = [r for r in results if all(str((r.get("ProviderIds") or {}).get(k)) == str(v) for k, v in wanted.items())]
            if not match:
                raise ValueError(f"No candidate with {wanted}; candidates: {rows}")
            applied = await client.post(f"/Items/RemoteSearch/Apply/{series_id}", params={"ReplaceAllImages": "true"}, json=match[0])
            applied.raise_for_status()
            return {"current": current, "applied": rows[results.index(match[0])]}

    @mcp.tool()
    async def jellyfin_livetv_tuners() -> dict:
        """List Jellyfin's Live TV tuner hosts and guide (EPG) providers: type, a label (the friendly name if set, else the URL's host), URL (query string dropped), max concurrent streams ("unlimited" when Jellyfin's TunerCount is 0) and, for guides, how many manual channel mappings exist (0 means everything is auto-matched). Shows where the Live TV channel list comes from."""
        async with make_client(config.jellyfin.url, headers=_headers()) as client:
            resp = await client.get("/System/Configuration/livetv")
            resp.raise_for_status()
            conf = resp.json()

            def _host(url: str) -> str:
                return urlsplit(url).netloc or url

            return {
                "tuners": [
                    {
                        "id": t.get("Id", ""),
                        "type": t.get("Type", ""),
                        "label": t.get("FriendlyName") or _host(t.get("Url") or ""),
                        "url": (t.get("Url") or "").split("?")[0],
                        "import_favorites_only": t.get("ImportFavoritesOnly", False),
                        "max_streams": t.get("TunerCount") or "unlimited",
                    }
                    for t in conf.get("TunerHosts", [])
                ],
                "guide_providers": [
                    {
                        "id": p.get("Id", ""),
                        "type": p.get("Type", ""),
                        "label": _host(p.get("Path") or ""),
                        "path": (p.get("Path") or "").split("?")[0],
                        "manual_channel_mappings": len(p.get("ChannelMappings") or []),
                    }
                    for p in conf.get("ListingProviders", [])
                ],
            }

    @mcp.tool()
    async def jellyfin_livetv_channels(
        search: str = "", limit: int = 100, offset: int = 0
    ) -> dict:
        """List Jellyfin's Live TV channels as clients see them, sorted by number, with a summary: total, number range, counts per number band (hundreds) and per source service (only when Jellyfin reports one), and names that appear more than once. Use it to spot stale or duplicate channels after renumbering. `search` matches the name; page with limit/offset."""
        params = {"startIndex": 0, "addCurrentProgram": "false"}
        if search:
            params["searchTerm"] = search
        async with make_client(config.jellyfin.url, headers=_headers()) as client:
            resp = await client.get("/LiveTv/Channels", params=params)
            resp.raise_for_status()
            body = resp.json()
        items = body.get("Items", [])

        def _num(c: dict) -> float:
            try:
                return float(c.get("Number") or "inf")
            except ValueError:
                return float("inf")

        items.sort(key=_num)
        by_service: dict[str, int] = {}
        by_band: dict[str, int] = {}
        names: dict[str, int] = {}
        for c in items:
            if c.get("ServiceName"):
                by_service[c["ServiceName"]] = by_service.get(c["ServiceName"], 0) + 1
            n = _num(c)
            band = "unnumbered" if n == float("inf") else f"{int(n // 100) * 100}-{int(n // 100) * 100 + 99}"
            by_band[band] = by_band.get(band, 0) + 1
            names[c.get("Name", "")] = names.get(c.get("Name", ""), 0) + 1
        numbered = [c.get("Number") for c in items if c.get("Number")]
        summary = {
            "total": body.get("TotalRecordCount", len(items)),
            "first_number": numbered[0] if numbered else None,
            "last_number": numbered[-1] if numbered else None,
            "by_number_band": by_band,
            "duplicate_names": {n: k for n, k in names.items() if k > 1 and n},
            "channels": [
                {
                    "number": c.get("Number", ""),
                    "name": c.get("Name", ""),
                    "id": c.get("Id", ""),
                    "service": c.get("ServiceName", ""),
                    "type": c.get("ChannelType", ""),
                }
                for c in items[offset:offset + limit]
            ],
        }
        if by_service:
            summary["by_service"] = by_service
        return summary
