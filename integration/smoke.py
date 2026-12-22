"""Run only in the disposable integration image with --network none."""

import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import requests
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support.ui import Select

sys.path.insert(0, str(Path.cwd()))
from torrent_parser import bencode, parse_torrent_bytes


def wait_for(function):
    for _ in range(100):
        try:
            if function():
                return
        except requests.ConnectionError:
            pass
        time.sleep(0.1)
    raise AssertionError(function)


def check_ui_responses(browser):
    # Simulate only the responses that cannot be reproduced with the local qBit peers.
    result = browser.execute_async_script("""
        const done = arguments[0];
        const original = window.fetch;
        async function exercise() {
            for (const code of [200, 409, 422, 503]) {
                window.fetch = async () => Response.json({status:'error', message:'test'}, {status:code});
                const rejected = await apiRequest('/test', {}, true).then(() => false, e => e.message === 'test');
                if (!rejected) return `accepted error ${code}`;
            }
            const data = {status:'ok', media_type:'movie', tmdb_type:'movie', query:'test',
                          raw_name:'test', tmdb_state:'ok', results:[{title:'Cached'}]};
            window.fetch = async () => Response.json(data);
            await handleAnalyze();
            window.fetch = async () => Response.json({...data, tmdb_state:'unavailable', results:[]});
            await handleAnalyze();
            if (!$('postersGrid').textContent.includes('Cached') ||
                !$('tmdbCountBadge').textContent.includes('Устарело')) return 'missing stale results';
            let release;
            window.fetch = () => new Promise(resolve => { release = resolve; });
            const late = handleAnalyze();
            resetAddForm();
            release(Response.json(data));
            await late;
            if (State.tmdbResults.length || $('btnAnalyze').disabled) return 'late response after reset';
            const draft = {internalAudio:[], internalSubs:[], externalAudio:[], differences:[],
                videos:[{relative_path:'E01.mkv'}], externalSubs:[{name:'RU', selected:true,
                mapping:{'E01.mkv':'E01.srt'}, files:[{relative_path:'E01.srt'}]}]};
            initMuxDraftState(101, {selected_tracks:{draft}});
            renderMuxTracks(101);
            if (document.querySelector('#muxMapping select').value !== 'E01.srt') return 'lost mux mapping';
            delete State.muxTrackDrafts[101];
            State.addMode = 'magnet';
            $('magnetInput').value = 'magnet:?xt=urn:btih:' + 'a'.repeat(40);
            let name = 'Old', sent = false;
            window.fetch = async url => {
                if (!url.includes('analyze')) sent = true;
                return Response.json({...data,cleaned_query:name,year:'2021',year_source:'tmdb',tmdb_id:2,
                    results:[{title:'Undated', year:'', id:3, media_type:'movie'}]});
            };
            await handleAnalyze();
            name = $('manualQuery').value = 'New';
            await handleAnalyze();
            if ($('plexTitle').value !== 'New') return 'first query retained previous title';
            selectTmdbCard(0);
            if ($('year').value || State.dates.tmdb_id !== 3) return 'inherited stale year';
            $('magnetInput').value += '&dn=Other';
            await handleAddTorrent(false);
            if (sent) return 'stale magnet submitted';
            $('magnetInput').dispatchEvent(new Event('input', {bubbles:true}));
            if ($('plexTitle').value || State.dates.tmdb_id || State.selectedTmdbItem) return 'stale magnet state';
            resetAddForm();
            return 'ok';
        }
        exercise().finally(() => { window.fetch = original; }).then(done, e => done(String(e)));
    """)
    assert result == 'ok', result
    print('Chromium: API errors, stale TMDB, late response and mux draft OK', flush=True)


def test_release(folder):
    import qbit

    url = "http://127.0.0.1:8000"
    wait_for(lambda: requests.get(url + "/api/health/ready").ok)
    print("Web API", qbit.web_api_version(), flush=True)
    data = bencode(
        {
            b"info": {
                b"name": b"Demo",
                b"piece length": 16384,
                b"pieces": hashlib.sha1(b"A" * 16384).digest() + hashlib.sha1(b"B" * 16384).digest(),
                b"files": [{b"length": 16384, b"path": [name]} for name in [b"E01.mkv", b"E02.mkv"]],
            }
        }
    )
    torrent = folder / "Demo.torrent"
    torrent.write_bytes(data)
    key = parse_torrent_bytes(data)["info_hash"]
    options = webdriver.ChromeOptions()
    options.binary_location = "/usr/bin/chromium"
    for arg in ["--headless", "--no-sandbox", "--disable-dev-shm-usage", "--window-size=1500,1200"]:
        options.add_argument(arg)
    with webdriver.Chrome(service=Service("/usr/bin/chromedriver"), options=options) as browser:
        try:
            browser.get(url)
            element = lambda name: browser.find_element(By.ID, name)
            wait = WebDriverWait(browser, 12)
            element("manualQuery").send_keys("Show.S02E03")
            element("btnAnalyze").click()
            wait.until(lambda b: element("mediaType").get_attribute("value") == "tv")
            Select(element("mediaType")).select_by_value("movie")
            element("btnAnalyze").click()
            wait.until(lambda b: element("btnAnalyze").is_enabled())
            assert element("mediaType").get_attribute("value") == "movie"
            assert "TMDB_API_KEY" in element("postersGrid").text
            check_ui_responses(browser)
            element('manualQuery').send_keys('Дюна (1984) [Ремастер 2021]')
            element('btnAnalyze').click()
            wait.until(lambda b: element('year').get_attribute('value') == '1984')
            assert '2021' in element('yearHint').text
            element('year').clear()
            element('year').send_keys('20O1')
            assert not browser.execute_script("return $('year').checkValidity()")
            element('year').clear()
            element('year').send_keys('1985')
            element('btnAnalyze').click()
            wait.until(lambda b: element('btnAnalyze').is_enabled())
            assert element('year').get_attribute('value') == '1985'
            browser.execute_script('resetAddForm()')
            print('Chromium: premiere, remaster, invalid year and manual correction OK', flush=True)
            element('manualQuery').send_keys('Смешарики_S02E04_720p')
            element('btnAnalyze').click()
            wait.until(lambda b: element('mediaType').get_attribute('value') == 'cartoon')
            assert element('mediaFormat').get_attribute('value') == 'tv'
            assert element('season').get_attribute('value') == '2'
            assert element('episode').get_attribute('value') == '4'
            Select(element('mediaFormat')).select_by_value('movie')
            element('btnAnalyze').click()
            wait.until(lambda b: element('btnAnalyze').is_enabled())
            assert not element('episodeFields').is_displayed()
            browser.execute_script('resetAddForm()')
            print('Chromium: animated series and manual format lock OK', flush=True)
            element("btnModeFile").click()
            element("torrentFileInput").send_keys(str(torrent))
            Select(element("mediaType")).select_by_value("tv")
            element("plexTitle").send_keys("Demo")
            element("reviewRequired").click()
            element("btnAddSelective").click()
            wait.until(lambda b: b.find_elements(By.CSS_SELECTOR, ".job-file-chk"))
            assert qbit.get_torrent_by_hash(key)["state"].startswith("stopped")
            browser.execute_script("State.sseEventSource.close(); initSSE()")
            wait.until(lambda b: b.execute_script("return State.sseEventSource.readyState===1"))
            print("Chromium: selective add and SSE reconnect OK", flush=True)
            browser.find_elements(By.CSS_SELECTOR, ".job-file-chk")[0].click()
            browser.find_element(By.CSS_SELECTOR, 'button[onclick^="submitSelectedFilesForJob"]').click()
            wait_for(
                lambda: qbit.get_torrent_by_hash(key)["state"].lower()
                in ("stalleddl", "downloading", "queueddl")
            )
            qbit.ensure_stopped(key)
            assert [item["index"] for item in qbit.list_torrent_files_no_pause(key) if item["selected"]] == [
                1
            ]
            print("qBittorrent: stop, priorities and start confirmed", flush=True)
            content = Path(qbit.get_torrent_by_hash(key)["content_path"])
            assert content.is_relative_to(folder), content
            content.mkdir(parents=True, exist_ok=True)
            (content / "E02.mkv").write_bytes(b"B" * 16384)
            qbit.qbit_post("/api/v2/torrents/recheck", data={"hashes": key})
            wait_for(lambda: qbit.get_torrent_by_hash(key)["progress_raw"] == 1)
            requests.post(url + "/api/jobs/trigger-check").raise_for_status()
            wait.until(lambda b: b.find_elements(By.CSS_SELECTOR, 'button[onclick^="openImportPlan"]'))[
                0
            ].click()
            inputs = wait.until(lambda b: b.find_elements(By.CSS_SELECTOR, "#importPlan tbody input"))
            inputs[2].clear()
            inputs[2].send_keys("9")
            element("savePlan").click()
            wait.until(lambda b: "S01E09" in element("importPlan").text)
            element("confirmPlan").click()
            wait_for(lambda: requests.get(url + "/api/history").json()["count"] == 1)
            assert requests.get(url + "/api/history").json()["items"][0]["episode"] == 9
            assert len(list((folder / "tv").rglob("*S01E09*.mkv"))) == 1
            print("Chromium: edit, confirm, import, history OK", flush=True)
        finally:
            errors = [log for log in browser.get_log("browser") if log["level"] == "SEVERE"]
            assert not errors, errors
    test_peer(folder, url)


def test_peer(folder, url):
    import qbit

    seed = folder / "seed"
    conf = seed / ".config/qBittorrent/qBittorrent.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text("[Preferences]\nWebUI\\LocalHostAuth=false\nWebUI\\Address=127.0.0.1\n")
    peer = subprocess.Popen(
        ["qbittorrent-nox", "--confirm-legal-notice", "--webui-port=8081", "--torrenting-port=51001"],
        env=dict(os.environ, HOME=str(seed)),
        stdout=subprocess.DEVNULL,
    )
    try:
        api = "http://127.0.0.1:8081/api/v2/torrents/"
        wait_for(lambda: requests.get(api + "info").ok)
        payload = b"M" * 16384
        (seed / "Magnet.mkv").write_bytes(payload)
        data = bencode(
            {
                b"info": {
                    b"name": b"Magnet.mkv",
                    b"piece length": len(payload),
                    b"pieces": hashlib.sha1(payload).digest(),
                    b"length": len(payload),
                }
            }
        )
        key = parse_torrent_bytes(data)["info_hash"]
        requests.post(
            api + "add", data={"savepath": str(seed)}, files={"torrents": ("Magnet.torrent", data)}
        ).raise_for_status()
        wait_for(lambda: any(t["progress"] == 1 for t in requests.get(api + "info").json()))
        result = requests.post(
            url + "/api/add-selective",
            data={
                "media_type": "movie",
                "title": "Magnet",
                "magnet": "magnet:?xt=urn:btih:" + key + "&dn=Magnet",
            },
        )
        assert result.ok, result.text
        wait_for(lambda: qbit.get_torrent_by_hash(key))
        qbit.qbit_post("/api/v2/torrents/addPeers", data={"hashes": key, "peers": "127.0.0.1:51001"})
        wait_for(lambda: qbit.list_torrent_files_no_pause(key))
        wait_for(lambda: requests.get(url + "/api/jobs").json()["items"][0]["status"] == "waiting_files")
        torrent = qbit.get_torrent_by_hash(key)
        assert torrent["state"] == "stoppedDL" and torrent["downloaded"] == 0, torrent
        print("qBittorrent: local peer magnet metadata, exact hash and stop before data OK", flush=True)
    finally:
        peer.terminate()
        peer.wait(timeout=10)


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        os.environ.update(
            HOME=tmp,
            DB_PATH=tmp + "/db.sqlite",
            STAGING_PATH=tmp + "/stage",
            MAIN_DATA_DISK_PATH=tmp,
            MOVIES_PATH=tmp + "/movies",
            TV_PATH=tmp + "/tv",
            DOWNLOAD_DISK_PATH=tmp,
            MIN_FREE_DLC_SPACE_GB="0",
            SSE_INTERVAL_SECONDS="1",
        )
        conf = root / ".config/qBittorrent/qBittorrent.conf"
        conf.parent.mkdir(parents=True)
        conf.write_text("[Preferences]\nWebUI\\LocalHostAuth=false\nWebUI\\Address=127.0.0.1\n")
        client = subprocess.Popen(["qbittorrent-nox", "--confirm-legal-notice"], stdout=subprocess.DEVNULL)
        app = subprocess.Popen(["uvicorn", "main:app", "--log-level", "warning"])
        try:
            test_release(root)
        finally:
            for child in [app, client]:
                child.terminate()
                child.wait(timeout=10)
