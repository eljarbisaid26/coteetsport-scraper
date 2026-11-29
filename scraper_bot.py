# -*- coding: utf-8 -*-
"""
Bot d'aspiration MDJS / Sisal Cote & Sport adapté à GitHub Actions.
Exécute une passe unique selon SCRAPE_MODE ("all" ou "live") :
 - Pré-match complet & all_odds (exécuté aux minutes 0 et 30)
 - Synchronisation LIVE des scores & clôture des matchs terminés (toutes les 5 min)
"""

import os
import re
import time
import random
import logging
import unicodedata
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional
import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("scraper_bot")

MDJS_API_BASE = "https://betting.sjmtech.ma/api/lettura-palinsesto-sport/palinsesto/prematch"
IMAGE_HOST = "https://betting.sjmtech.ma"
START_PAGE_URL = "https://www.coteetsport.ma/cote-sport/sport/football"

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.environ.get("PRONO_SUPABASE_SERVICE_ROLE_KEY", "").strip()
SCRAPE_MODE = os.environ.get("SCRAPE_MODE", "live").strip().lower()

_SCORES_CACHE: Dict[str, tuple] = {}


def human_pause(min_sec: float = 0.8, max_sec: float = 2.0) -> None:
    time.sleep(random.uniform(min_sec, max_sec))


def parse_kickoff(raw_date) -> str:
    if not raw_date:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if isinstance(raw_date, str) and ("T" in raw_date or "-" in raw_date):
        try:
            clean = raw_date.replace("Z", "+00:00").strip()
            dt = datetime.fromisoformat(clean)
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            return raw_date[:19] + "Z" if len(raw_date) >= 19 else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        val = float(raw_date)
        ts_sec = (val / 1000.0) if val > 1e11 else val
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts_sec))
    except Exception:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def slugify(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = text.encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^\w\s-]", "", text).strip().lower()
    return re.sub(r"[-\s]+", "-", text)


def split_teams(desc: str):
    for sep in [" - ", " vs ", " VS ", " v "]:
        if sep in desc:
            p = desc.split(sep, 1)
            return p[0].strip(), p[1].strip()
    return desc.strip(), "Adversaire"


def build_duo_image(sisal_id: str) -> str:
    return f"{IMAGE_HOST}/ns-images/duo/ma/{sisal_id}.png"


def absolute_url(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    if path.startswith("http://") or path.startswith("https://"):
        return path
    return f"{IMAGE_HOST}{path if path.startswith('/') else '/' + path}"


def create_driver():
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.chrome.service import Service

    opts = Options()
    opts.add_argument("--headless=new")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_argument("--window-size=1366,768")
    opts.add_argument("--lang=fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7")
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)
    opts.add_argument(
        "user-agent=Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    opts.page_load_strategy = "eager"

    driver_binary = None
    for p in ["/usr/bin/chromedriver", "/usr/local/bin/chromedriver", "/usr/lib/chromium-browser/chromedriver"]:
        if os.path.exists(p):
            driver_binary = p
            break

    if driver_binary:
        logger.info(f"🔧 Utilisation ChromeDriver : {driver_binary}")
        driver = webdriver.Chrome(service=Service(executable_path=driver_binary), options=opts)
    else:
        driver = webdriver.Chrome(options=opts)

    driver.execute_cdp_cmd(
        "Page.addScriptToEvaluateOnNewDocument",
        {
            "source": """
                Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
                Object.defineProperty(navigator, 'languages', { get: () => ['fr-FR', 'fr', 'en-US'] });
                window.chrome = window.chrome || { runtime: {} };
            """
        },
    )
    driver.set_script_timeout(90)
    driver.set_page_load_timeout(35)

    logger.info("🌐 Connexion à Cote & Sport MDJS...")
    driver.get(START_PAGE_URL)
    human_pause(3.5, 5.5)
    return driver


def normalize_batch(batch: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not batch:
        return []
    all_keys = set()
    for item in batch:
        all_keys.update(item.keys())
    return [{k: item.get(k, None) for k in all_keys} for item in batch]


def upsert_matches_to_supabase(matches_data: List[Dict[str, Any]], check_protection=False) -> int:
    if not matches_data or not SUPABASE_KEY:
        return 0
    url = f"{SUPABASE_URL}/rest/v1/matches"
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates",
    }

    payloads = []
    if check_protection:
        try:
            ids = [m["sisal_id"] for m in matches_data]
            check_url = f"{url}?sisal_id=in.({','.join(ids[:100])})&select=sisal_id,status"
            r_chk = requests.get(check_url, headers=headers, timeout=10)
            existing_status = {row["sisal_id"]: row["status"] for row in (r_chk.json() if r_chk.status_code == 200 else [])}
        except Exception:
            existing_status = {}

        for m in matches_data:
            st = existing_status.get(m["sisal_id"])
            if st in ["LIVE", "FINISHED"]:
                m_copy = dict(m)
                m_copy["status"] = st
                payloads.append(m_copy)
            else:
                payloads.append(m)
    else:
        payloads = matches_data

    saved = 0
    chunk_size = 50
    for i in range(0, len(payloads), chunk_size):
        norm_chunk = normalize_batch(payloads[i:i + chunk_size])
        try:
            r = requests.post(f"{url}?on_conflict=sisal_id", headers=headers, json=norm_chunk, timeout=30)
            if r.status_code in [200, 201, 204]:
                saved += len(norm_chunk)
            else:
                logger.warning(f"[!] Supabase {r.status_code}: {r.text[:150]}")
        except Exception as e:
            logger.error(f"[!] Erreur enregistrement Supabase: {e}")
    return saved


def enregistrer_import_run(nb_matchs: int, nb_comps: int, duree_sec: float, statut="success", err_msg=None):
    if not SUPABASE_KEY:
        return
    try:
        url = f"{SUPABASE_URL}/rest/v1/import_runs"
        headers = {
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Content-Type": "application/json",
        }
        payload = {
            "status": statut,
            "matches_count": nb_matchs,
            "competitions_count": nb_comps,
            "duration_seconds": duree_sec,
            "error_message": err_msg,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        requests.post(url, headers=headers, json=payload, timeout=10)
    except Exception:
        pass


def extraire_et_sauvegarder_prematch(driver) -> int:
    t0 = time.time()
    logger.info("⚽ [PRÉ-MATCH] Début de l'aspiration des compétitions et cotes...")

    tree_script = """
    const [base, done] = arguments;
    fetch(`${base}/alberaturaPrematch`, {
        headers: { 'Accept': 'application/json, text/plain, */*' },
        credentials: 'include'
    })
        .then(r => r.ok ? r.json() : Promise.reject(new Error('HTTP ' + r.status)))
        .then(data => done({ ok: true, data }))
        .catch(err => done({ ok: false, error: err.toString() }));
    """
    try:
        res = driver.execute_async_script(tree_script, MDJS_API_BASE) or {}
    except Exception as e:
        logger.error(f"[!] Erreur script arbre: {e}")
        return 0

    if not res.get("ok") or not res.get("data"):
        logger.error(f"[!] Impossible de charger l'arbre des compétitions : {res.get('error')}")
        enregistrer_import_run(0, 0, time.time() - t0, statut="failed", err_msg="Échec alberaturaPrematch")
        return 0

    alberatura = res["data"]
    comps = {}
    for cid, c in (alberatura.get("classificationMap") or {}).items():
        if str(c.get("sportId") or c.get("disciplinaId") or "") != "1":
            continue
        country = c.get("description") or c.get("descrizione") or "International"
        country_logo = c.get("urlIcon") or c.get("urlIcona")
        is_intl = (country.upper() in ["MONDE", "INTERNATIONAL", "EUROPE", "AFRIQUE", "AMERIQUE", "ASIE"] or "INT" in country.upper())
        for m in (c.get("manifestazioneKeyDataList") or []):
            k = str(m.get("key") or m.get("manifestazioneKey") or "")
            if k:
                comps[k] = {
                    "key": k,
                    "league": m.get("descrizione") or "",
                    "logo": absolute_url(m.get("urlIcona") or m.get("urlIcon")),
                    "country": country,
                    "country_logo": absolute_url(country_logo),
                    "is_international": is_intl,
                }

    counts = alberatura.get("eventsNumberByManifestazioneTutti") or {}
    manifestations = [c for k, c in comps.items() if int(counts.get(k) or 0) > 0 or not counts]
    logger.info(f"⚽ [PRÉ-MATCH] {len(manifestations)} compétitions actives trouvées")

    total_matches = []
    total_markets_count = 0
    batch_size = 3
    consecutive_empty_batches = 0

    fetch_batch_script = """
    const [keys, base, done] = arguments;
    (async () => {
        const CATEGORY_RULES = [
            [/MI-?TEMPS|1ERE|2EME|1ÈRE|2ÈME|HALFTIME/i, "Mi-temps"],
            [/SCORE EXACT|SCORE CORRECT|RESULTAT EXACT/i, "Scores"],
            [/JOUEUR|BUTEUR|MARQUEUR|CARTON|TIRS|CORNER/i, "Joueurs & stats"],
            [/BUT|GOAL|OVER|UNDER|PLUS DE|MOINS DE|TOTAL|LES DEUX/i, "Buts"],
            [/1X2|DOUBLE CHANCE|RESULTAT|VAINQUEUR|HANDICAP/i, "Populaires"]
        ];
        function categorize(str) {
            for (const [re, cat] of CATEGORY_RULES) {
                if (re.test(str)) return cat;
            }
            return "Autres";
        }

        const cleanMatches = [];
        for (const k of keys) {
            try {
                const r = await fetch(`${base}/schedaManifestazione/0/${k}?deep=true`, {
                    headers: { 'Accept': 'application/json, text/plain, */*' },
                    credentials: 'include'
                });
                if (!r.ok) continue;
                const j = await r.json();
                if (!j) continue;

                const evs = {};
                for (const e of (j.avvenimentoFeList || [])) {
                    if (!e.codiceAvvenimento || !e.descrizione) continue;
                    evs[e.codiceAvvenimento] = {
                        id: String(e.codiceAvvenimento),
                        key: e.key || ('1-' + e.codiceAvvenimento),
                        desc: e.descrizione,
                        date: e.data,
                        comp_key: k,
                        markets: []
                    };
                }

                const sm = j.scommessaMap || {};
                const im = j.infoAggiuntivaMap || {};
                const seenKeys = new Set();

                for (const ik in im) {
                    const info = im[ik];
                    const aid = info.codiceAvvenimento;
                    if (!evs[aid]) continue;

                    const sc = sm[info.codiceScommessa] || {};
                    const mName = (info.descrizione || sc.descrizione || "").trim();
                    const mCode = info.codiceScommessa || sc.codiceScommessa || 0;
                    const dedupeKey = `${aid}-${mCode}-${mName}`;
                    if (seenKeys.has(dedupeKey)) continue;
                    seenKeys.add(dedupeKey);

                    const outcomes = [];
                    for (const row of (info.esitoList || [])) {
                        for (const es of (row || [])) {
                            if (!es || es.quota == null) continue;
                            const oddVal = typeof es.quota === "number" ? (es.quota > 100 ? es.quota / 100.0 : es.quota) : parseFloat(es.quota);
                            if (isNaN(oddVal) || oddVal <= 1.0) continue;
                            outcomes.push({
                                selection_id: es.codiceEsito,
                                label: (es.descrizione || es.desc || "").trim(),
                                odd: Number(oddVal.toFixed(2)),
                                raw_quota: es.quota
                            });
                        }
                    }

                    if (outcomes.length > 0) {
                        evs[aid].markets.push({
                            market_id: mCode,
                            market_name: mName,
                            category: categorize(mName),
                            selections: outcomes
                        });
                    }
                }

                for (const aid in evs) {
                    if (evs[aid].markets.length > 0) {
                        cleanMatches.push(evs[aid]);
                    }
                }
            } catch (e) {}
        }
        done(cleanMatches);
    })();
    """

    for i in range(0, len(manifestations), batch_size):
        chunk = manifestations[i:i + batch_size]
        keys = [c["key"] for c in chunk]
        try:
            ev_list = driver.execute_async_script(fetch_batch_script, keys, MDJS_API_BASE) or []
        except Exception as e:
            logger.warning(f"⚠️ Erreur lot {i}: {e}")
            ev_list = []

        if not ev_list:
            consecutive_empty_batches += 1
        else:
            consecutive_empty_batches = 0

        for ev in ev_list:
            cod_avv = ev["id"]
            item = comps.get(ev["comp_key"]) or {}
            home, away = split_teams(ev["desc"])
            kickoff_iso = parse_kickoff(ev.get("date"))
            markets = ev.get("markets") or []
            total_markets_count += len(markets)

            total_matches.append({
                "sisal_id": cod_avv,
                "home_team": home,
                "away_team": away,
                "country_name": item.get("country") or "International",
                "country_flag": item.get("country_logo"),
                "league_name": item.get("league") or "Ligue",
                "competition_key": ev["comp_key"],
                "competition_logo": item.get("logo"),
                "is_international": item.get("is_international", False),
                "kickoff": kickoff_iso,
                "status": "UPCOMING",
                "all_odds": markets,
                "raw": {
                    "event_key": ev.get("key"),
                    "match_slug": f"{slugify(home)}-vs-{slugify(away)}",
                    "duo_image": build_duo_image(cod_avv),
                    "markets_available": len(markets),
                },
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            })

        logger.info(f"  Progression : {min(i + batch_size, len(manifestations))}/{len(manifestations)} ligues ({len(total_matches)} matchs préparés)")

        # Si les 4 premiers lots (12 ligues) ne retournent aucun match, stop rapide pour éviter un blocage prolongé
        if len(total_matches) == 0 and consecutive_empty_batches >= 4:
            logger.warning("⚠️ [PRÉ-MATCH] 0 match sur les premiers lots (blocage IP hors Maroc ou filtre Akamai). Arrêt anticipé.")
            break

        human_pause(1.2, 2.6)
        if (i // batch_size + 1) % 6 == 0:
            human_pause(3.5, 6.0)

    saved = upsert_matches_to_supabase(total_matches, check_protection=True)
    elapsed = round(time.time() - t0, 2)
    enregistrer_import_run(saved, len(manifestations), elapsed, statut="success")
    logger.info(f"✓ [PRÉ-MATCH TERMINÉ] : {saved} matchs importés avec {total_markets_count} marchés de cotes en {elapsed}s.")
    return saved


def extraire_livescore_sisal(ls: dict, kickoff_iso: str = None):
    if not ls or not isinstance(ls, dict):
        return None, None, None, "LIVE"

    score_home = None
    score_away = None
    score_list = ls.get("scoreList") or []
    has_period1 = False

    for s in score_list:
        stype = str(s.get("type") or "").strip().lower()
        if stype == "current":
            if s.get("team1") is not None:
                score_home = int(s["team1"])
            if s.get("team2") is not None:
                score_away = int(s["team2"])
        elif stype == "period1":
            has_period1 = True

    if score_home is None and score_list:
        for s in reversed(score_list):
            if s.get("team1") is not None and s.get("team2") is not None:
                score_home = int(s["team1"])
                score_away = int(s["team2"])
                break

    final_score = f"{score_home} - {score_away}" if (score_home is not None and score_away is not None) else None

    status_desc = str(ls.get("statusDescription") or "").lower()
    status_short = str(ls.get("statusShortDescription") or "").lower()
    play_time_ms = ls.get("playTimeMs")

    if "mi-temps" in status_desc or "half" in status_desc or status_short == "ht":
        minute_str = "MT"
    elif play_time_ms and isinstance(play_time_ms, (int, float)) and play_time_ms > 0:
        now_ms = int(time.time() * 1000)
        elapsed_min = max(0, int((now_ms - play_time_ms) / 60000)) if play_time_ms > 1e11 else max(0, int(play_time_ms / 60000))
        if has_period1:
            total_min = 45 + elapsed_min
            minute_str = f"90+{total_min - 90}'" if total_min > 90 else f"{total_min}'"
        else:
            total_min = elapsed_min
            minute_str = f"45+{total_min - 45}'" if total_min > 45 else f"{max(1, total_min)}'"
    else:
        minute_str = "LIVE"

    return score_home, score_away, final_score, minute_str


def synchroniser_live_et_scores(driver) -> int:
    global _SCORES_CACHE

    script = """
    const [done] = arguments;
    (async () => {
        try {
            const tree = await fetch('https://betting.sjmtech.ma/api/lettura-palinsesto-sport/palinsesto/live/alberatura', {
                headers: { 'Accept': 'application/json, text/plain, */*' },
                credentials: 'include'
            }).then(r => r.json());
            let topScores = {};
            try {
                const top = await fetch('https://betting.sjmtech.ma/api/lettura-palinsesto-sport/palinsesto/live/v1/top-match?offerId=0', {
                    headers: { 'Accept': 'application/json, text/plain, */*' },
                    credentials: 'include'
                }).then(r => r.json());
                (function walk(node) {
                    if (!node || typeof node !== 'object') return;
                    if (Array.isArray(node)) { node.forEach(walk); return; }
                    if (node.codiceAvvenimento && node.livescore) {
                        topScores[String(node.codiceAvvenimento)] = node.livescore;
                    }
                    for (const key in node) walk(node[key]);
                })(top);
            } catch (e) {}
            done({ tree, topScores });
        } catch (e) {
            done(null);
        }
    })();
    """
    try:
        res = driver.execute_async_script(script) or {}
    except Exception as e:
        logger.warning(f"⚠️ Erreur script direct LIVE: {e}")
        return 0

    tree = res.get("tree") or {}
    top_scores = res.get("topScores") or {}
    ev_map = tree.get("avvenimentoFeMap") or {}

    live_ids = set()
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    updated_count = 0

    url = f"{SUPABASE_URL}/rest/v1/matches"
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=representation",
    }
    session = requests.Session()

    for ev_id, ev in ev_map.items():
        if str(ev.get("codiceDisciplina") or "") != "1":
            continue
        home = (ev.get("firstCompetitor") or {}).get("description") or ""
        away = (ev.get("secondCompetitor") or {}).get("description") or ""
        if not home or not away:
            continue

        cod_avv = str(ev.get("codiceAvvenimento") or ev_id)
        live_ids.add(cod_avv)

        ls = top_scores.get(cod_avv) or ev.get("livescore") or {}
        ko_live = parse_kickoff(ev.get("data") or ev.get("startDate") or now_iso)
        score_home, score_away, final_score, minute_str = extraire_livescore_sisal(ls, ko_live)

        if score_home is not None and score_away is not None:
            _SCORES_CACHE[cod_avv] = (score_home, score_away, final_score)
        elif cod_avv in _SCORES_CACHE:
            score_home, score_away, final_score = _SCORES_CACHE[cod_avv]

        patch_payload = {
            "status": "LIVE",
            "score_home": score_home,
            "score_away": score_away,
            "final_score": final_score,
            "updated_at": now_iso,
            "raw": {
                "live_minute": minute_str,
                "duo_image": build_duo_image(cod_avv),
                "is_live": True,
            },
        }

        try:
            r_patch = session.patch(f"{url}?sisal_id=eq.{cod_avv}", headers=headers, json=patch_payload, timeout=8)
            if r_patch.status_code in [200, 204] and r_patch.json():
                updated_count += 1
            else:
                insert_payload = {
                    "sisal_id": cod_avv,
                    "home_team": home,
                    "away_team": away,
                    "country_name": "International",
                    "league_name": "Direct",
                    "kickoff": ko_live,
                    "status": "LIVE",
                    "score_home": score_home,
                    "score_away": score_away,
                    "final_score": final_score,
                    "all_odds": [],
                    "updated_at": now_iso,
                    "raw": {
                        "live_minute": minute_str,
                        "duo_image": build_duo_image(cod_avv),
                        "is_live": True,
                    },
                }
                r_ins = session.post(
                    url,
                    headers={
                        "apikey": SUPABASE_KEY,
                        "Authorization": f"Bearer {SUPABASE_KEY}",
                        "Content-Type": "application/json",
                    },
                    json=insert_payload,
                    timeout=8,
                )
                if r_ins.status_code in [200, 201]:
                    updated_count += 1
        except Exception as e:
            logger.warning(f"⚠️ Erreur sync match {cod_avv}: {e}")

    logger.info(f"🔴 [LIVE] {updated_count} matchs actualisés ({len(live_ids)} actifs dans le flux)")
    cloturer_matchs_termines(live_ids, session)
    return updated_count


def cloturer_matchs_termines(live_ids: set, session: Optional[requests.Session] = None):
    try:
        url = f"{SUPABASE_URL}/rest/v1/matches"
        headers = {
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Content-Type": "application/json",
        }
        sess = session or requests.Session()
        r = sess.get(f"{url}?status=eq.LIVE&select=sisal_id,kickoff,score_home,score_away", headers=headers, timeout=10)
        if r.status_code != 200:
            return

        db_live = r.json() or []
        now_ts = time.time()
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        nb_closed = 0

        for row in db_live:
            sid = row.get("sisal_id")
            if sid not in live_ids:
                ko = row.get("kickoff") or ""
                try:
                    ko_ts = datetime.fromisoformat(ko.replace("Z", "+00:00")).timestamp()
                except Exception:
                    ko_ts = now_ts

                if (now_ts - ko_ts) >= (105 * 60):
                    sh = row.get("score_home")
                    sa = row.get("score_away")
                    score_str = f"{sh} - {sa}" if (sh is not None and sa is not None) else "Terminé"
                    patch_r = sess.patch(
                        f"{url}?sisal_id=eq.{sid}",
                        headers=headers,
                        json={
                            "status": "FINISHED",
                            "final_score": score_str,
                            "finished_at": now_iso,
                            "updated_at": now_iso,
                        },
                        timeout=10,
                    )
                    if patch_r.status_code in [200, 204]:
                        nb_closed += 1

        if nb_closed > 0:
            logger.info(f"🏁 [FINISHED] {nb_closed} matchs terminés archivés avec succès.")
    except Exception as e:
        logger.warning(f"⚠️ Erreur lors de la clôture des matchs: {e}")


def run_once() -> None:
    t0 = time.time()
    logger.info("==================================================================")
    logger.info(f"🚀 EXÉCUTION DU SCRAPER (mode={SCRAPE_MODE})")
    logger.info("==================================================================")

    if not SUPABASE_URL.startswith("https://") or not SUPABASE_KEY:
        logger.error("[!] SUPABASE_URL ou PRONO_SUPABASE_SERVICE_ROLE_KEY manquant.")
        raise SystemExit(1)

    driver = None
    try:
        driver = create_driver()
        if SCRAPE_MODE == "all":
            extraire_et_sauvegarder_prematch(driver)
            human_pause(1.5, 3.0)
        synchroniser_live_et_scores(driver)
        elapsed = round(time.time() - t0, 2)
        logger.info(f"✓ Passe terminée en {elapsed}s.")
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass
        logger.info("Navigateur fermé.")


if __name__ == "__main__":
    run_once()
