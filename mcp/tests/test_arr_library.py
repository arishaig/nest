import pytest

from nest_mcp.tools import arr, arr_library
from helpers import load_tools, patch_http

GB = 1024**3


def _profile(pid, name, allowed, cutoff, formats=()):
    # API order is lowest quality first.
    order = ["WEBDL-1080p", "Bluray-2160p", "Remux-2160p"]
    return {"id": pid, "name": name, "upgradeAllowed": True, "cutoff": cutoff, "minFormatScore": 0, "cutoffFormatScore": 0,
            "items": [{"quality": {"id": i + 1, "name": n}, "items": [], "allowed": n in allowed} for i, n in enumerate(order)],
            "formatItems": [{"format": f, "name": n, "score": s} for f, n, s in formats]}


MAX = _profile(8, "Max Quality", {"WEBDL-1080p", "Bluray-2160p", "Remux-2160p"}, 3, [(1, "DV", 100)])
LITE = _profile(9, "No Remux", {"WEBDL-1080p", "Bluray-2160p"}, 2, [(1, "DV", 50), (2, "Bad", -10000)])


async def test_profile_diff_shows_cutoff_and_differences(monkeypatch):
    patch_http(monkeypatch, arr, {"/api/v3/qualityprofile": [MAX, LITE]})
    out = await load_tools(arr_library)["arr_profile_diff"](service="radarr", profile="No Remux", compare_to="8")
    p = out["profile"]
    assert p["allowed_best_first"] == ["Bluray-2160p", "WEBDL-1080p"] and p["disallowed"] == ["Remux-2160p"]
    assert p["cutoff"] == "Bluray-2160p" and p["allowed_below_cutoff"] == ["WEBDL-1080p"]
    assert out["diff"]["allowed_only_in_compare_to"] == ["Remux-2160p"]
    assert out["diff"]["score_differences"] == {"Bad": [-10000, 0], "DV": [50, 100]}
    with pytest.raises(ValueError):
        await load_tools(arr_library)["arr_profile_diff"](service="radarr", profile="nope")
    with pytest.raises(ValueError):
        await load_tools(arr_library)["arr_profile_diff"](service="lidarr", profile="1")


def _movie(i, title, pid, q, gb):
    return {"id": i, "title": title, "year": 2000, "qualityProfileId": pid,
            "movieFile": {"size": int(gb * GB), "quality": {"quality": {"name": q}}}}


async def test_radarr_report_flags_disallowed_and_bounds(monkeypatch):
    patch_http(monkeypatch, arr, {
        "/api/v3/qualityprofile": [MAX, LITE],
        "/api/v3/movie": [_movie(1, "A", 9, "Remux-2160p", 50), _movie(2, "B", 9, "Bluray-2160p", 20),
                          _movie(3, "C", 8, "Remux-2160p", 80), {"id": 4, "title": "NoFile", "qualityProfileId": 9}],
    })
    t = load_tools(arr_library)["radarr_library_report"]
    out = await t(limit=2)
    s = out["summary"]
    assert s["movies_with_file"] == 3 and s["flagged"] == 1 and s["flagged_gb"] == 50.0 and s["est_savings_gb"] == 35.0
    assert [r["title"] for r in out["largest"]] == ["C", "A"] and out["truncated"]
    only = await t(only_flagged=True)
    assert [r["title"] for r in only["largest"]] == ["A"]


async def test_sonarr_report_totals_and_detail(monkeypatch):
    patch_http(monkeypatch, arr, {
        "/api/v3/qualityprofile": [{"id": 1, "name": "Max", "items": []}],
        "/api/v3/series": [
            {"id": 1, "title": "Big", "year": 2000, "qualityProfileId": 1, "statistics": {"sizeOnDisk": 100 * GB, "episodeFileCount": 10}},
            {"id": 2, "title": "Small", "year": 2001, "qualityProfileId": 1, "statistics": {"sizeOnDisk": 2 * GB, "episodeFileCount": 10}},
            {"id": 3, "title": "Empty", "year": 2002, "qualityProfileId": 1, "statistics": {}},
        ],
        "/api/v3/episodefile": [{"size": 10 * GB, "quality": {"quality": {"name": "WEBDL-2160p"}}}],
    })
    out = await load_tools(arr_library)["sonarr_library_report"](limit=2, detail_top=1)
    assert out["summary"]["total_gb"] == 102.0 and out["summary"]["by_profile"]["Max"]["count"] == 3
    assert [r["title"] for r in out["largest"]] == ["Big", "Small"] and out["truncated"]
    assert out["largest"][0]["quality_mix"] == {"WEBDL-2160p": {"count": 1, "gb": 10.0}}
    assert "quality_mix" not in out["largest"][1]
    assert [r["title"] for r in out["heavy"]] == ["Big"]


def _release(title, q, gb, cfs=(), rej=(), seeders=5, guid="g"):
    return {"title": title, "quality": {"quality": {"name": q}}, "size": int(gb * GB), "customFormats": [{"id": i, "name": n} for i, n in cfs],
            "rejections": list(rej), "seeders": seeders, "guid": guid, "indexerId": 7, "age": 3}


async def test_replace_plan_rescores_against_target(monkeypatch):
    patch_http(monkeypatch, arr, {
        "/api/v3/movie/5": {"id": 5, "title": "M", "year": 2000, "runtime": 120, "qualityProfileId": 8,
                            "movieFile": {"size": 60 * GB, "quality": {"quality": {"name": "Remux-2160p"}}}},
        "/api/v3/qualityprofile": [MAX, LITE],
        "/api/v3/release": [
            _release("remux", "Remux-2160p", 60, guid="r"),
            _release("uhd", "Bluray-2160p", 20, [(1, "DV")], ["Quality for release is lower than existing file"], guid="u"),
            _release("bad", "Bluray-2160p", 15, [(2, "Bad")], guid="b"),
            _release("blocked", "WEBDL-1080p", 5, rej=["Release is blocklisted"], guid="k"),
            _release("web", "WEBDL-1080p", 6, guid="w"),
        ],
        "/api/v3/config/mediamanagement": {"recycleBin": "", "recycleBinCleanupDays": 7},
    })
    out = await load_tools(arr_library)["radarr_replace_plan"](movie_id=5, target_profile_id=9)
    order = [c["guid"] for c in out["candidates"]]
    assert order[:2] == ["u", "w"] and out["viable"] == 2
    top = out["candidates"][0]
    assert top["target_score"] == 50 and top["savings_gb"] == 40.0 and top["est_mbps"] > 0
    by = {c["guid"]: c for c in out["candidates"]}
    assert not by["r"]["viable"] and not by["b"]["viable"] and by["k"]["blocking_rejections"] == ["Release is blocklisted"]
    assert "recycle_warning" in out and "warning" not in out


async def test_replace_plan_warns_when_nothing_fits_and_handles_timeout(monkeypatch):
    patch_http(monkeypatch, arr, {
        "/api/v3/movie/5": {"id": 5, "title": "M", "year": 2000, "qualityProfileId": 8},
        "/api/v3/qualityprofile": [MAX, LITE],
        "/api/v3/release": [_release("remux", "Remux-2160p", 60)],
        "/api/v3/config/mediamanagement": (500, {}),
    })
    out = await load_tools(arr_library)["radarr_replace_plan"](movie_id=5, target_profile_id=9)
    assert out["viable"] == 0 and "warning" in out and out["recycle_warning"]


async def test_replace_finish_states_and_force_only_upgrade_rejections(monkeypatch):
    posted = {}

    def command(request):
        posted["body"] = request.content
        return {"id": 3}

    held = {"movieId": 5, "downloadId": "D1", "title": "x", "status": "completed", "sizeleft": 0, "trackedDownloadState": "importBlocked"}
    patch_http(monkeypatch, arr, {
        "/api/v3/queue": {"records": [held]},
        "/api/v3/manualimport": [
            {"path": "/data/a.mkv", "size": 20 * GB, "quality": {"quality": {"name": "Bluray-2160p"}},
             "rejections": [{"reason": "Not an upgrade for existing movie file"}], "downloadId": "D1"},
            {"path": "/data/sample.mkv", "rejections": [{"reason": "Sample"}]},
        ],
        "/api/v3/command": command,
    })
    t = load_tools(arr_library)["radarr_replace_finish"]
    prev = await t(movie_id=5)
    assert prev["importable"] == 1 and not prev["applied"] and "body" not in posted
    done = await t(movie_id=5, apply=True)
    assert done["applied"] and b"/data/a.mkv" in posted["body"] and b"sample" not in posted["body"]


async def test_replace_finish_not_queued_and_still_downloading(monkeypatch):
    patch_http(monkeypatch, arr, {"/api/v3/queue": {"records": [{"movieId": 9}]}})
    assert "Nothing in Radarr's queue" in (await load_tools(arr_library)["radarr_replace_finish"](movie_id=5))["note"]
    patch_http(monkeypatch, arr, {"/api/v3/queue": {"records": [
        {"movieId": 5, "downloadId": "D", "title": "t", "status": "downloading", "sizeleft": 5 * 1024**2, "trackedDownloadState": "downloading"}]}})
    out = await load_tools(arr_library)["radarr_replace_finish"](movie_id=5)
    assert out["waiting"][0]["mb_left"] == 5 and not out["applied"]


async def test_replace_finish_refuses_when_only_non_upgrade_rejections(monkeypatch):
    patch_http(monkeypatch, arr, {
        "/api/v3/queue": {"records": [{"movieId": 5, "downloadId": "D", "sizeleft": 0, "trackedDownloadState": "importBlocked"}]},
        "/api/v3/manualimport": [{"path": "/x", "rejections": [{"reason": "Sample"}]}],
    })
    out = await load_tools(arr_library)["radarr_replace_finish"](movie_id=5, apply=True)
    assert "error" in out and not out["applied"]


async def test_profile_diff_reports_disallowed_quality_ranked_under_cutoff(monkeypatch):
    # Remux ranked lowest and disallowed, cutoff Bluray: existing remuxes would still be upgrade targets.
    lite = _profile(9, "No Remux", {"WEBDL-1080p", "Bluray-2160p"}, 2)
    lite["items"] = [lite["items"][2], lite["items"][0], lite["items"][1]]
    patch_http(monkeypatch, arr, {"/api/v3/qualityprofile": [lite]})
    p = (await load_tools(arr_library)["arr_profile_diff"](service="radarr", profile="9"))["profile"]
    assert p["disallowed_below_cutoff"] == ["Remux-2160p"] and p["allowed_below_cutoff"] == ["WEBDL-1080p"]
