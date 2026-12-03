import pytest

from nest_mcp.tools import jellyfin
from helpers import load_tools, patch_http


async def test_livetv_channels_summary_sorted(monkeypatch):
    patch_http(monkeypatch, jellyfin, {"/LiveTv/Channels": {"TotalRecordCount": 4, "Items": [
        {"Number": "5250", "Name": "CBS News", "Id": "a", "ServiceName": "Live TV", "ChannelType": "TV"},
        {"Number": "2", "Name": "After School", "Id": "b", "ServiceName": "Live TV", "ChannelType": "TV"},
        {"Number": "101", "Name": "CBS News", "Id": "c", "ServiceName": "Live TV", "ChannelType": "TV"},
        {"Number": "", "Name": "Odd", "Id": "d", "ServiceName": "Other", "ChannelType": "TV"},
    ]}})
    out = await load_tools(jellyfin)["jellyfin_livetv_channels"](limit=2)
    assert out["total"] == 4
    assert [c["number"] for c in out["channels"]] == ["2", "101"]
    assert out["first_number"] == "2" and out["last_number"] == "5250"
    assert out["by_service"] == {"Live TV": 3, "Other": 1}
    assert out["by_number_band"] == {"5200-5299": 1, "0-99": 1, "100-199": 1, "unnumbered": 1}
    assert out["duplicate_names"] == {"CBS News": 2}


async def test_livetv_tuners_drops_query_strings(monkeypatch):
    patch_http(monkeypatch, jellyfin, {"/System/Configuration/livetv": {
        "TunerHosts": [{"Id": "t1", "Type": "hdhomerun", "FriendlyName": "Tunarr",
                        "Url": "http://tunarr:8000?key=secret", "TunerCount": 2}],
        "ListingProviders": [{"Id": "p1", "Type": "xmltv", "Name": "Dispatcharr",
                              "Path": "http://d/output/epg?token=secret",
                              "ChannelMappings": [{"a": 1}]}],
    }})
    out = await load_tools(jellyfin)["jellyfin_livetv_tuners"]()
    assert out["tuners"][0]["url"] == "http://tunarr:8000"
    assert out["guide_providers"][0]["path"] == "http://d/output/epg"
    assert out["guide_providers"][0]["manual_channel_mappings"] == 1
    assert out["tuners"][0]["label"] == "Tunarr" and out["tuners"][0]["max_streams"] == 2


async def test_livetv_channels_omits_service_when_jellyfin_reports_none(monkeypatch):
    patch_http(monkeypatch, jellyfin, {"/LiveTv/Channels": {"TotalRecordCount": 2, "Items": [
        {"Number": "1", "Name": "A", "Id": "a", "ServiceName": "", "ChannelType": "TV"},
        {"Number": "150", "Name": "B", "Id": "b", "ChannelType": "TV"},
    ]}})
    out = await load_tools(jellyfin)["jellyfin_livetv_channels"]()
    assert "by_service" not in out
    assert out["by_number_band"] == {"0-99": 1, "100-199": 1}


async def test_livetv_tuners_labels_and_unset_values(monkeypatch):
    patch_http(monkeypatch, jellyfin, {"/System/Configuration/livetv": {
        "TunerHosts": [{"Id": "t1", "Type": "m3u", "FriendlyName": None,
                        "Url": "http://dispatcharr-main:9191/output/m3u", "TunerCount": 0}],
        "ListingProviders": [{"Id": "p1", "Type": "xmltv", "Path": "http://tunarr:8000/api/xmltv.xml"}],
    }})
    out = await load_tools(jellyfin)["jellyfin_livetv_tuners"]()
    assert out["tuners"][0]["label"] == "dispatcharr-main:9191"
    assert out["tuners"][0]["max_streams"] == "unlimited"
    assert out["guide_providers"][0]["label"] == "tunarr:8000"
    assert out["guide_providers"][0]["manual_channel_mappings"] == 0


async def test_refresh_all_and_named_series(monkeypatch):
    calls = []

    def post(request):
        calls.append((request.url.path, dict(request.url.params)))
        return (204, "")

    patch_http(monkeypatch, jellyfin, {
        "/Library/Refresh": post,
        "/Items": {"Items": [{"Id": "a", "Name": "The Twilight Zone", "ProductionYear": 2002},
                             {"Id": "b", "Name": "The Twilight Zone Redux"}]},
        "/Items/a/Refresh": post,
    })
    tool = load_tools(jellyfin)["jellyfin_refresh"]
    assert (await tool())["refreshing"] == "all libraries"
    out = await tool(series="the twilight zone", replace_metadata=True)
    assert [i["id"] for i in out["refreshing"]] == ["a"] and out["replace_metadata"] is True
    path, params = calls[-1]
    assert path == "/Items/a/Refresh" and params["ReplaceAllMetadata"] == "true" and params["Recursive"] == "true"
    with pytest.raises(ValueError, match="No Jellyfin series"):
        await tool(series="Nope")


async def test_refresh_notifies_specific_paths(monkeypatch):
    sent = []

    def post(request):
        import json
        sent.append(json.loads(request.content))
        return (204, "")

    patch_http(monkeypatch, jellyfin, {"/Library/Media/Updated": post})
    out = await load_tools(jellyfin)["jellyfin_refresh"](
        created_paths=["/data/media/tv/TZ (1959)"], deleted_paths=["/data/media/tv/TZ (2002)"])
    assert sent[0]["Updates"] == [
        {"Path": "/data/media/tv/TZ (2002)", "UpdateType": "Deleted"},
        {"Path": "/data/media/tv/TZ (1959)", "UpdateType": "Created"},
    ]
    assert out["notified"] == sent[0]["Updates"]


async def test_identify_lists_then_applies(monkeypatch):
    import json
    applied = []
    cands = [
        {"Name": "The Twilight Zone", "ProductionYear": 2002, "ProviderIds": {"Tvdb": "78611"}},
        {"Name": "The Twilight Zone", "ProductionYear": 1959, "ProviderIds": {"Tvdb": "73587"}, "Overview": "Rod Serling"},
    ]

    def apply(request):
        applied.append((request.url.path, json.loads(request.content)))
        return (204, "")

    patch_http(monkeypatch, jellyfin, {
        "/Items": {"Items": [{"Id": "e7", "Name": "The Twilight Zone", "ProductionYear": 1959, "ProviderIds": {"Tvdb": "78611"}}]},
        "/Items/RemoteSearch/Series": cands,
        "/Items/RemoteSearch/Apply/e7": apply,
    })
    tool = load_tools(jellyfin)["jellyfin_identify"]
    listed = await tool(series_id="e7")
    assert listed["current"]["provider_ids"] == {"Tvdb": "78611"} and len(listed["candidates"]) == 2
    out = await tool(series_id="e7", tvdb_id="73587", apply=True)
    assert out["applied"]["year"] == 1959 and applied[0][1]["ProviderIds"]["Tvdb"] == "73587"
    with pytest.raises(ValueError, match="needs tvdb_id, tmdb_id or imdb_id"):
        await tool(series_id="e7", apply=True)
    with pytest.raises(ValueError, match="No candidate"):
        await tool(series_id="e7", tvdb_id="1", apply=True)
    cands.append({"Name": "TZ", "ProductionYear": 1959, "ProviderIds": {"Tmdb": "6357"}})
    out = await tool(series_id="e7", tmdb_id="6357", apply=True)
    assert out["applied"]["provider_ids"] == {"Tmdb": "6357"} and applied[-1][1]["ProviderIds"]["Tmdb"] == "6357"


async def test_identify_unknown_item(monkeypatch):
    patch_http(monkeypatch, jellyfin, {"/Items": {"Items": []}})
    with pytest.raises(ValueError, match="No Jellyfin item"):
        await load_tools(jellyfin)["jellyfin_identify"](series_id="zz")


async def test_series_listing(monkeypatch):
    patch_http(monkeypatch, jellyfin, {"/Items": {"Items": [
        {"Id": "e7", "Name": "TZ", "ProductionYear": 1959, "Path": "/data/media/tv/TZ (1959)",
         "ProviderIds": {"Tvdb": "73587"}}]}})
    out = await load_tools(jellyfin)["jellyfin_series"](search="TZ")
    assert out == [{"id": "e7", "name": "TZ", "year": 1959, "path": "/data/media/tv/TZ (1959)",
                    "tvdb": "73587", "tmdb": None}]


async def test_tasks_list_start_stop(monkeypatch):
    seen = []

    def run(request):
        seen.append(request.method)
        return (204, "")

    patch_http(monkeypatch, jellyfin, {
        "/ScheduledTasks": [{"Name": "Scan Media Library", "Id": "t1", "State": "Running",
                             "CurrentProgressPercentage": 0, "LastExecutionResult": {"Status": "Completed"}}],
        "/ScheduledTasks/Running/t1": run,
    })
    tool = load_tools(jellyfin)["jellyfin_tasks"]
    assert (await tool())[0]["state"] == "Running"
    await tool(action="stop", task="scan media library")
    await tool(action="start", task="Scan Media Library")
    assert seen == ["DELETE", "POST"]
    with pytest.raises(ValueError, match="No Jellyfin task"):
        await tool(action="stop", task="nope")
    with pytest.raises(ValueError, match="action must"):
        await tool(action="bogus")


async def test_plugins_sorted_non_active_first(monkeypatch):
    patch_http(monkeypatch, jellyfin, {"/Plugins": [
        {"Name": "Webhook", "Version": "1", "Status": "Active", "Id": "a", "CanUninstall": True},
        {"Name": "Broken", "Version": "2", "Status": "Malfunctioned", "Id": "b", "CanUninstall": True},
    ]})
    out = await load_tools(jellyfin)["jellyfin_plugins"]()
    assert [p["name"] for p in out] == ["Broken", "Webhook"] and out[0]["status"] == "Malfunctioned"


# ── media info / sessions (hand-built from Jellyfin 10.x/12 API schemas, not recorded) ──

async def test_media_info_flags_dts_and_pgs(monkeypatch):
    patch_http(monkeypatch, jellyfin, {"/Items": {"Items": [{
        "Id": "m1", "Name": "The Blues Brothers", "ProductionYear": 1980, "Type": "Movie",
        "MediaSources": [{
            "Id": "s1", "Path": "/data/media/movies/TBB/TBB.mkv", "Container": "mkv",
            "Size": 45 * 1024**3, "Bitrate": 41_000_000, "RunTimeTicks": 133 * 600_000_000,
            "MediaStreams": [
                {"Type": "Video", "Codec": "hevc", "Profile": "Main 10", "Width": 3840, "Height": 2160,
                 "VideoRangeType": "HDR10", "RealFrameRate": 23.976, "BitRate": 38_000_000},
                {"Type": "Audio", "Codec": "dts", "Profile": "DTS-HD MA", "Channels": 8, "IsDefault": True},
                {"Type": "Audio", "Codec": "ac3", "Channels": 6},
                {"Type": "Subtitle", "Codec": "hdmv_pgs_subtitle", "Language": "eng"},
                {"Type": "Subtitle", "Codec": "subrip", "Language": "eng", "IsTextSubtitleStream": True},
            ],
        }],
    }]}})
    out = await load_tools(jellyfin)["jellyfin_media_info"](search="blues")
    src = out[0]["sources"][0]
    assert src["bitrate_mbps"] == 41.0 and src["runtime_min"] == 133 and src["size_gb"] == 45.0
    assert src["video"][0]["range"] == "HDR10" and src["video"][0]["resolution"] == "3840x2160"
    assert "converted" in src["audio"][0]["note"] and src["audio"][1]["note"] == ""
    assert "burn-in" in src["subtitles"][0]["note"] and src["subtitles"][1]["note"] == ""


async def test_media_info_year_filter_and_needs_input(monkeypatch):
    patch_http(monkeypatch, jellyfin, {"/Items": {"Items": [
        {"Id": "a", "Name": "Dune", "ProductionYear": 1984, "MediaSources": []},
        {"Id": "b", "Name": "Dune", "ProductionYear": 2021, "MediaSources": []},
    ]}})
    out = await load_tools(jellyfin)["jellyfin_media_info"](search="dune", year=2021)
    assert [i["id"] for i in out] == ["b"]
    with pytest.raises(ValueError):
        await load_tools(jellyfin)["jellyfin_media_info"]()


async def test_sessions_report_play_method_and_transcode_reasons(monkeypatch):
    patch_http(monkeypatch, jellyfin, {"/Sessions": [{
        "UserName": "u", "Client": "Jellyfin Tizen", "ApplicationVersion": "1.2", "DeviceName": "Samsung TV",
        "NowPlayingItem": {"Name": "TBB", "Type": "Movie", "RunTimeTicks": 100},
        "PlayState": {"PositionTicks": 50, "PlayMethod": "Transcode"},
        "TranscodingInfo": {"VideoCodec": "h264", "AudioCodec": "aac", "IsVideoDirect": False, "IsAudioDirect": False,
                            "Bitrate": 8_000_000, "TranscodeReasons": ["AudioCodecNotSupported"]},
    }]})
    out = (await load_tools(jellyfin)["jellyfin_sessions"]())[0]
    assert out["play_method"] == "Transcode" and out["client_version"] == "1.2"
    assert out["transcode"]["reasons"] == ["AudioCodecNotSupported"] and out["transcode"]["bitrate_mbps"] == 8.0
    assert out["transcode"]["video_direct"] is False


def _item(name, sources):
    return {"Name": name, "ProductionYear": 2000, "MediaSources": sources}


def _src(path, gb, *, rng="HDR10", dv=None, audio=("eac3",), subs=("subrip",), height=2160):
    streams = [{"Type": "Video", "Codec": "hevc", "Height": height, "VideoRangeType": rng, "DvProfile": dv}]
    streams += [{"Type": "Audio", "Codec": a} for a in audio] + [{"Type": "Subtitle", "Codec": s} for s in subs]
    return {"Path": path, "Container": "mkv", "Size": int(gb * 1024**3), "MediaStreams": streams}


async def test_dedupe_report_lists_extra_versions(monkeypatch):
    patch_http(monkeypatch, jellyfin, {"/Items": {"Items": [
        _item("One", [_src("/m/One.mkv", 6)]),
        _item("Two", [_src("/m/Two remux.mkv", 45), _src("/m/Two x265.mkv", 6), _src("/m/Two 1080.mp4", 1)]),
    ]}})
    t = load_tools(jellyfin)["media_dedupe_report"]
    out = await t()
    assert out["titles_with_extra_versions"] == 1 and out["extra_gb_total"] == 7.0
    assert out["items"][0]["files"][0]["file"] == "Two remux.mkv" and out["items"][0]["versions"] == 3
    with pytest.raises(ValueError):
        await t(kind="Series")


async def test_library_media_report_flags(monkeypatch):
    patch_http(monkeypatch, jellyfin, {"/Items": {"Items": [
        _item("DV5", [_src("/m/dv5.mkv", 30, rng="DOVI", dv=5)]),
        _item("DTS", [_src("/m/dts.mkv", 20, audio=("dts", "truehd"))]),
        _item("Fine", [_src("/m/fine.mkv", 10, audio=("dts", "ac3"), height=1080, rng="SDR")]),
        _item("PGS", [_src("/m/pgs.mkv", 15, subs=("pgssub",))]),
    ]}})
    t = load_tools(jellyfin)["jellyfin_library_media_report"]
    out = await t()
    assert out["files"] == 4 and out["by_resolution"] == {"2160p": 3, "1080p": 1} and out["items"] == []
    assert [i["name"] for i in (await t(flag="dv5"))["items"]] == ["DV5"]
    assert [i["name"] for i in (await t(flag="risky_audio"))["items"]] == ["DTS"]
    assert [i["name"] for i in (await t(flag="bitmap_subs"))["items"]] == ["PGS"]
    with pytest.raises(ValueError):
        await t(flag="x")
