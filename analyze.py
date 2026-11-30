# -*- coding: utf-8 -*-
"""지수 정기/수시 변경 예측 엔진

공식 방법론(KRX 지수 방법론 원문) 기준으로 심사대상기간 누적 데이터를 이용해
KOSPI 200 / KOSDAQ 150 / KOSPI 100·50 정기변경 편출입을 시뮬레이션하고,
FnGuide TOP-N 계열·MSCI·특례편입·캡 트리거 모니터링 결과를 data/analysis.json 으로 저장.

사용: python analyze.py
"""
import copy
import json
import math
import sqlite3
import sys
from calendar import monthrange
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

from flow_calculation import adjusted_weights
from classification_scenarios import classification_comparison, gics_smallcap_comparison, load_collection_status, load_mapping
from ipo_eligibility import assess_first15
from calendar_events import CALENDAR_YEARS, next_cycle, review_availability, review_windows, events_upcoming
from market_dates import anchor_stocks, completed_session_date, current_universe, korea_now, latest_completed_date, usable_fx
from security_types import metadata_quality

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).parent
DATA = ROOT / "data"

# WICS 대분류 → KRX(GICS 참고) 산업군
WICS_TO_GICS = {"G10": "에너지", "G15": "소재", "G20": "산업재", "G25": "자유소비재", "G30": "필수소비재",
                "G35": "헬스케어", "G40": "금융및부동산", "G45": "정보기술", "G50": "커뮤니케이션서비스", "G55": "유틸리티"}
# WICS 중분류가 GICS와 다른 대표 케이스 (GICS 기준으로 보정)
WICS_MID_FIX = {"전기제품": "산업재"}          # 2차전지(LG엔솔·삼성SDI·에코프로비엠 등): GICS 전기장비=산업재
# KOSPI 200 섹터 ETF 보유 → GICS 산업군 (섹터지수 방법론 별표1)
K200_SECTOR_ETF = {
    "kospi200_it": "정보기술", "k200s_fin": "금융및부동산", "k200s_health": "헬스케어", "k200s_comm": "커뮤니케이션서비스",
    "k200s_discr": "자유소비재", "k200s_ind": "산업재", "k200s_heavy": "산업재",
    "k200s_enerchem": None,   # 에너지(G10) or 소재(화학)
    "k200s_steel": "소재", "k200s_const": None,   # 산업재(건설) or 소재(건축자재)
    "k200s_staples": None,    # 필수소비재 or 유틸리티
}
FIF = {}   # implied float ratio (main에서 채움)
EXCLUDE_NAME_KW = ("스팩", "선박투자", "맵스리얼티")   # SPAC·선박투자회사 (리츠는 접미사로 별도 판정)
INFRA_INVESTMENT_NAMES = {"맥쿼리인프라", "KB발해인프라"}   # 일반 사업회사의 '인프라' 상호와 구분
# WICS 분류가 GICS 상식과 다른 개별 종목 수동 보정 (코드: 산업군)
SECTOR_OVERRIDE = {}   # KRX 공식 GICS 사용 후 수동 보정 불필요 (WICS 폴백 전용)


def is_excluded_name(nm):
    return nm.endswith("리츠") or nm in INFRA_INVESTMENT_NAMES or any(k in nm for k in EXCLUDE_NAME_KW)


def load():
    con = sqlite3.connect(DATA / "market.sqlite")
    con.row_factory = sqlite3.Row
    stocks = {r["code"]: dict(r) for r in con.execute("SELECT * FROM stock")}
    meta = {k: v for k, v in con.execute("SELECT k, v FROM meta")}
    holdings = json.loads((DATA / "holdings.json").read_text(encoding="utf-8"))
    etfs = json.loads((DATA / "etf_master.json").read_text(encoding="utf-8"))
    return con, stocks, meta, holdings, etfs


def _period_stats(con, start, end, code=None):
    code_filter = " AND code=?" if code is not None else ""
    params = (start, end, code) if code is not None else (start, end)
    rows = con.execute(
        f"""WITH sessions AS (SELECT date FROM daily GROUP BY date HAVING MAX(trdval)>0)
           SELECT code, COUNT(*) n, AVG(close*shares) avg_mcap, AVG(trdval) avg_trdval, MAX(date) last, MIN(date) first
           FROM daily WHERE date BETWEEN ? AND ? AND date IN (SELECT date FROM sessions)
           AND close IS NOT NULL AND shares IS NOT NULL{code_filter} GROUP BY code""",
        params).fetchall()
    out = {r["code"]: {"n": r["n"], "avg_mcap": r["avg_mcap"], "avg_trdval": r["avg_trdval"], "last": r["last"], "first": r["first"]} for r in rows}
    ends = con.execute(
        f"""WITH sessions AS (SELECT date FROM daily GROUP BY date HAVING MAX(trdval)>0)
           SELECT d.code, d.date, d.close FROM daily d JOIN
           (SELECT code, MIN(date) mn, MAX(date) mx FROM daily WHERE date BETWEEN ? AND ? AND date IN (SELECT date FROM sessions){code_filter} GROUP BY code) g
           ON g.code=d.code AND (d.date=g.mn OR d.date=g.mx)""", params).fetchall()
    px = {}
    for r in ends:
        px.setdefault(r["code"], {})[r["date"]] = r["close"]
    for c, st in out.items():
        p0, p1 = px.get(c, {}).get(st["first"]), px.get(c, {}).get(st["last"])
        st["ret_period"] = (p1 / p0 - 1) if (p0 and p1) else None
    return out


def load_review_events():
    """공식 공시로 확인한 심사기간 재설정 사유만 읽는다. 주식수 변동으로 추정하지 않는다."""
    payload = json.loads((DATA / "krx_review_events.json").read_text(encoding="utf-8"))
    if payload.get("schema_version") != 1:
        raise ValueError("지원하지 않는 KRX 심사기간 이벤트 형식입니다.")
    return payload["events"]


def adjust_review_periods(con, stats, start, end, as_of, review_events):
    """공시일과 효력일이 모두 관측 범위 안인 이벤트만 종목별 심사기간에 반영한다."""
    end = min(end, as_of)
    by_code = defaultdict(list)
    for event in review_events:
        if (event["type"] in ("merger", "split", "trading_resumption")
                and event["published_date"] <= as_of
                and start < event["effective_date"] <= end):
            by_code[event["code"]].append(event)
    adjusted = dict(stats)
    for code, events in by_code.items():
        events = sorted(events, key=lambda e: e["effective_date"])
        replacement = _period_stats(con, events[-1]["effective_date"], end, code).get(code)
        if replacement is None:
            adjusted.pop(code, None)
        else:
            replacement["review_events"] = events
            adjusted[code] = replacement
    return adjusted


def period_stats(con, start, end, as_of=None, review_events=None):
    """심사기간 일평균 시총·거래대금. 이벤트는 명시한 호출에만 반영한다."""
    as_of = as_of or latest_completed_date(con)
    end = min(end, as_of)
    stats = _period_stats(con, start, end)
    if review_events:
        stats = adjust_review_periods(con, stats, start, end, as_of, review_events)
    return stats


def implied_float(holdings, stocks, keys=("kospi200", "kosdaq150", "msci_korea")):
    """유동시가총액 가중 ETF의 PDF 비중 vs 전체 시총 비중으로 종목별 유동비율(FIF) 역산.
    FIF_i ∝ (w_i / mcap_i), 최댓값 기준 1.0으로 정규화 후 0.05~1.0 클리핑. 데이터 없는 종목은 None."""
    out = {}
    for k in keys:
        h = holdings.get(k)
        if not h:
            continue
        rows = [r for r in h["rows"] if r.get("code") and r.get("weight") and stocks.get(r["code"], {}).get("mktcap")]
        if not rows:
            continue
        ratios = {r["code"]: r["weight"] / stocks[r["code"]]["mktcap"] for r in rows}
        # 상위 10% 분위의 값을 FIF=1.0 기준으로 정규화 (완전유동 종목이 존재한다고 가정)
        vals = sorted(ratios.values(), reverse=True)
        ref = vals[max(0, int(len(vals) * 0.1))]
        for c, v in ratios.items():
            f = max(0.05, min(1.0, v / ref))
            out.setdefault(c, f)
    return out


def recent_mcap_stats(con, ndays, as_of=None, code=None):
    """전 시장의 최근 완료 매매일을 공유하여 종목별 평균시총을 계산한다."""
    code_filter = " AND code=?" if code is not None else ""
    params = (as_of or latest_completed_date(con), ndays)
    if code is not None:
        params += (code,)
    rows = con.execute(
        f"""WITH sessions AS (SELECT date FROM daily WHERE date<=? GROUP BY date
             HAVING MAX(trdval)>0 ORDER BY date DESC LIMIT ?)
           SELECT code, AVG(close*shares) avg_mcap, COUNT(*) n FROM daily
           WHERE date IN (SELECT date FROM sessions) AND close*shares>0{code_filter} GROUP BY code""", params)
    return {r[0]: {"avg_mcap": r[1], "n": r[2]} for r in rows}


def recent_avg_mcap(con, code, ndays, as_of=None):
    return recent_mcap_stats(con, ndays, as_of, code).get(code, {}).get("avg_mcap")


GICS_SEC_NM = {"10": "에너지", "15": "소재", "20": "산업재", "25": "자유소비재", "30": "필수소비재", "35": "헬스케어",
               "40": "금융및부동산", "45": "정보기술", "50": "커뮤니케이션서비스", "55": "유틸리티", "60": "금융및부동산"}


def gics_sector(st, in_sector_etf, scheme="kospi200"):
    """KRX 산업군: ① KRX 공식 GICS 분류(index.krx.co.kr 산업별 종목현황) ② 섹터 ETF 보유 ③ WICS(+보정) 순으로 결정.
    scheme='kosdaq150' 이면 금융(40)과 부동산(60)을 분리(11개 산업군)."""
    g = st.get("gics_sec")
    if g:
        if scheme == "kosdaq150" and g in ("40", "60"):
            return ("금융" if g == "40" else "부동산"), "KRX GICS"
        return GICS_SEC_NM.get(g, g), "KRX GICS"
    wics = st.get("wics_sec")
    mid = st.get("wics_mid") or ""
    base = WICS_TO_GICS.get(wics)
    if mid in WICS_MID_FIX:
        base = WICS_MID_FIX[mid]
    if st["code"] in SECTOR_OVERRIDE:
        return SECTOR_OVERRIDE[st["code"]], "수동보정"
    key = in_sector_etf.get(st["code"])
    if key:
        fixed = K200_SECTOR_ETF.get(key)
        if fixed:
            return fixed, "섹터ETF"
        if key == "k200s_enerchem":
            return ("에너지" if wics == "G10" else "소재"), "섹터ETF"
        if key == "k200s_const":
            return ("소재" if wics == "G15" else "산업재"), "섹터ETF"
        if key == "k200s_staples":
            return ("유틸리티" if wics == "G55" else "필수소비재"), "섹터ETF"
    return base, ("WICS" if base else None)


def eligible(st, ref_date, min_listing_months=6, is_cur=False):
    """심사대상 여부 (관리종목·유동비율 데이터 없음 → 미반영). 기존 구성종목(특례편입·분할 신설법인)은 상장기간 요건 예외"""
    nm = st["name"]
    if st.get("review_ready") is False:
        return False, "현재 유니버스 밖" if not st["universe_active"] else f"기준일 가격 없음 (마지막 {st.get('price_as_of') or '없음'})"
    if is_excluded_name(nm):
        return False, "리츠/스팩/인프라/선박"
    if st["code"][0] == "9":
        return False, "외국주권/DR"
    ld = st.get("listing_date")
    if ld and not is_cur:
        listed = datetime.strptime(ld.replace("-", ""), "%Y%m%d").date()
        month_index = listed.year * 12 + listed.month - 1 + min_listing_months
        year, month = divmod(month_index, 12)
        anniversary = date(year, month + 1, min(listed.day, monthrange(year, month + 1)[1]))
        if anniversary.strftime("%Y%m%d") > ref_date:
            return False, f"신규상장 {min_listing_months}개월 미만"
    return True, None


def simulate(univ, current, N, cum_pct, liq_pct, keep_buf, new_buf, sector_min_share=None, min_sector_exist=3, new_requires_primary=True):
    """KRX 대표지수 구성종목 선정 시뮬레이션 (1차·2차·3차 선정)

    univ: list of dict(code, name, sector, avg_mcap, avg_trdval, is_cur)
    """
    by_sec = defaultdict(list)
    for u in univ:
        by_sec[u["sector"]].append(u)
    total_mcap = sum(u["avg_mcap"] for u in univ)
    dropped_sectors = []
    selected = set()
    for sec, lst in by_sec.items():
        sec_mcap = sum(u["avg_mcap"] for u in lst)
        if sector_min_share and sec_mcap / total_mcap < sector_min_share:
            dropped_sectors.append(sec)
            for u in lst:
                u.update(status="산업군제외", note=f"산업군 시총 {sec_mcap/total_mcap*100:.2f}% <1%")
            continue
        lst.sort(key=lambda u: -u["avg_mcap"])
        n_sec = len(lst)
        liq_cut = math.floor(n_sec * liq_pct + 1e-9)
        by_trd = sorted(lst, key=lambda u: -u["avg_trdval"])
        for i, u in enumerate(by_trd):
            u["trd_rank"] = i + 1
            u["liq_ok"] = (i + 1) <= liq_cut
        cum = 0.0
        reached = False
        for i, u in enumerate(lst):
            u["mcap_rank"] = i + 1
            cum += u["avg_mcap"]
            u["cum_share"] = cum / sec_mcap
            u["primary"] = (not reached)
            if not reached and cum / sec_mcap >= cum_pct:
                reached = True
        n_exist = sum(1 for u in lst if u["is_cur"])
        for u in lst:
            u["n_sector"] = n_sec
            u["n_exist"] = n_exist
            u["rank_ratio"] = (u["mcap_rank"] / n_exist) if n_exist else None
            first = u["primary"] and u["liq_ok"]
            if u["is_cur"]:
                keep = u["liq_ok"] and n_exist and u["mcap_rank"] <= n_exist * keep_buf
                sel = first or keep
                u["status"] = "유지" if sel else "편출"
            else:
                if n_exist < min_sector_exist:
                    sel = first
                else:
                    sel = u["liq_ok"] and u["mcap_rank"] <= n_exist * new_buf and (u["primary"] or not new_requires_primary)
                u["status"] = "신규편입" if sel else "미선정"
            if sel:
                selected.add(u["code"])
    # 3차: 종목수 조정
    sel_list = [u for u in univ if u["code"] in selected]
    if len(sel_list) < N:
        pool = sorted([u for u in univ if u["code"] not in selected and u.get("liq_ok") and u.get("status") != "산업군제외"],
                      key=lambda u: -u["avg_mcap"])
        for u in pool[: N - len(sel_list)]:
            selected.add(u["code"])
            u["status"] = "유지(3차충원)" if u["is_cur"] else "신규편입(3차충원)"
    elif len(sel_list) > N:
        sel_list.sort(key=lambda u: u["avg_mcap"])
        for u in sel_list[: len(sel_list) - N]:
            selected.discard(u["code"])
            u["status"] = "편출(3차초과)" if u["is_cur"] else "미선정(3차초과)"
    return selected, dropped_sectors


def market_common_ranks(stocks, stats, market):
    """정기심사 필터 전, 해당 시장의 현재 보통주 전체를 동일 기간 평균시총으로 정렬한다."""
    codes = [c for c, st in stocks.items() if st["market"] == market and st["is_common"]
             and st.get("universe_active", True) and stats.get(c, {}).get("avg_mcap")]
    codes.sort(key=lambda c: (-stats[c]["avg_mcap"], c))
    return {c: i + 1 for i, c in enumerate(codes)}


def apply_small_cap_exclusion(univ, selected, max_rank=300):
    """KOSDAQ150 6.4.5의 재량 제외를 적용하는 추정 시나리오. 대체할 종목이 있어야 교체한다."""
    selected = set(selected)
    base_rows = [u for u in univ if u["code"] in selected]
    result = {"applied": True, "discretionary": True, "threshold_rank": max_rank,
              "base_adds": sum(not u["is_cur"] for u in base_rows),
              "base_dels": sum(u["is_cur"] and u["code"] not in selected for u in univ),
              "base_n_selected": len(selected), "removed": [], "replacements": [], "unreplaced": []}
    victims = sorted([u for u in base_rows if (u.get("market_mcap_rank") or 0) > max_rank],
                     key=lambda u: (u["avg_mcap"], u["code"]))
    candidates = sorted([u for u in univ if u["code"] not in selected and u.get("liq_ok")
                         and u.get("status") != "산업군제외"
                         and 0 < (u.get("market_mcap_rank") or 0) <= max_rank],
                        key=lambda u: (-u["avg_mcap"], u["code"]))

    def describe(u):
        return {k: u.get(k) for k in ("code", "name", "market_mcap_rank", "note")}

    for i, victim in enumerate(victims):
        reason = f"코스닥 보통주 전체 평균시총 {victim['market_mcap_rank']}위 > {max_rank}위"
        if i >= len(candidates):
            victim["note"] = f"{reason}; 소형주 재량제외 대체 후보 부족으로 유지"
            result["unreplaced"].append(describe(victim))
            continue
        replacement = candidates[i]
        selected.remove(victim["code"])
        selected.add(replacement["code"])
        victim["status"] = "편출(소형주 재량제외)" if victim["is_cur"] else "미선정(소형주 재량제외)"
        victim["discretionary_action"] = "small_cap_exclusion"
        victim["note"] = f"{reason}; KRX 재량제외 적용 추정 → {replacement['name']} 대체"
        replacement["status"] = "유지(소형주 재량대체)" if replacement["is_cur"] else "신규편입(소형주 재량대체)"
        replacement["discretionary_action"] = "small_cap_replacement"
        replacement["note"] = f"{victim['name']} 소형주 재량제외 적용 추정에 따른 유동성 충족 차순위 대체"
        result["removed"].append(describe(victim))
        result["replacements"].append(describe(replacement))
    return selected, result


def select_krx_rows(univ, cur, cfg, new_requires_primary=True):
    """Pure selection shared by GICS and reclassified, otherwise frozen rows."""
    key = "kosdaq150" if cfg.get("market") == "KOSDAQ" else "kospi200"
    selected, dropped = simulate(univ, cur, cfg["N"], cfg["cum"], cfg["liq"], cfg["keep_buf"], cfg["new_buf"],
                                 sector_min_share=cfg.get("sector_min_share"), min_sector_exist=3,
                                 new_requires_primary=new_requires_primary)
    smallcap_rule = None
    if cfg.get("small_cap_exclusion", key == "kosdaq150"):
        selected, smallcap_rule = apply_small_cap_exclusion(univ, selected)
    # 대형주 특례는 자동 편입하지 않고 전체 심사대상 최근 15매매일 순위로 후보를 표시한다.
    ranked_recent = sorted([u for u in univ if u["mcap15"] and u["mcap15_n_days"] == 15],
                           key=lambda u: (-u["mcap15"], u["code"]))
    for i, u in enumerate(ranked_recent):
        u["mcap15_rank"] = i + 1
    adds = sorted([u for u in univ if u["code"] in selected and not u["is_cur"]], key=lambda u: -u["avg_mcap"])
    dels = sorted([u for u in univ if u["code"] not in selected and u["is_cur"]], key=lambda u: u["avg_mcap"])
    # 확신도: 임계값(버퍼·누적시총·유동성)까지의 여유. 경계(±1순위 이내)는 '低'
    for u in adds:
        rr = u.get("rank_ratio") or 0
        margin = min(cfg["new_buf"] - rr, (cfg["cum"] - (u.get("cum_share") or 0)) if u.get("primary") else 0.05)
        n_ex = u.get("n_exist") or 1
        u["confidence"] = "高" if (cfg["new_buf"] - rr) * n_ex >= 3 and (u.get("cum_share") or 1) <= cfg["cum"] - 0.03 else ("中" if (cfg["new_buf"] - rr) * n_ex >= 1.5 else "低")
        if "3차" in (u.get("status") or "") or u.get("risk"):
            u["confidence"] = "低"
        u["conf_note"] = f"순위 여유 {(cfg['new_buf'] - rr) * n_ex:.1f}위, 누적 {((u.get('cum_share') or 0)*100):.1f}%"
    for u in dels:
        rr = u.get("rank_ratio") or 0
        n_ex = u.get("n_exist") or 1
        over = (rr - cfg["keep_buf"]) * n_ex
        if u.get("liq_ok") is False:
            u["confidence"], u["conf_note"] = "中", "거래대금 순위 미달"
        elif u.get("status") == "산업군제외":
            u["confidence"], u["conf_note"] = "低", "산업군 시총 1% 미만 판정(분류 민감)"
        else:
            u["confidence"] = "高" if over >= 3 else ("中" if over >= 1.5 else "低")
            u["conf_note"] = f"유지버퍼 초과 {over:.1f}위"
    for u in adds + dels:
        if u.get("discretionary_action"):
            u["confidence"], u["conf_note"] = "低", "소형주 재량제외 적용 추정(거래소 확정 아님)"
    # 경계 종목: 기존 - rank_ratio 0.95~1.3 / 신규 - primary & rank_ratio 0.7~1.0 or cum 0.8~0.9
    watch_keep = sorted([u for u in univ if u["is_cur"] and u["code"] in selected and u.get("rank_ratio") and u["rank_ratio"] >= 0.9],
                        key=lambda u: -u["rank_ratio"])
    watch_new = sorted([u for u in univ if not u["is_cur"] and u["code"] not in selected and u.get("rank_ratio") is not None
                        and u["rank_ratio"] <= 1.3 and (u.get("cum_share", 1) <= min(0.95, cfg["cum"] + 0.1) or u.get("primary"))],
                       key=lambda u: u["rank_ratio"])[:25]
    sectors = defaultdict(lambda: {"n_univ": 0, "n_exist": 0, "n_sel": 0, "mcap": 0.0})
    for u in univ:
        s = sectors[u["sector"]]
        s["n_univ"] += 1
        s["n_exist"] += int(u["is_cur"])
        s["n_sel"] += int(u["code"] in selected)
        s["mcap"] += u["avg_mcap"]
    fields = ["code", "name", "sector", "sector_src", "avg_mcap", "avg_trdval", "n_days", "mcap_rank", "n_exist", "n_sector",
              "rank_ratio", "cum_share", "trd_rank", "liq_ok", "primary", "status", "mktcap_now", "close", "listing_date", "mcap15", "note",
              "is_cur", "cur_weight", "fif", "confidence", "conf_note", "ret_period", "risk", "price_as_of", "price_status", "universe_as_of",
              "review_start", "review_end", "review_events", "market_mcap_rank", "mcap15_rank", "mcap15_n_days", "discretionary_action"]

    def pick(u):
        value = {k: u.get(k) for k in fields}
        if "gics_baseline_sector" in u:
            value["gics_baseline_sector"] = u["gics_baseline_sector"]
        return value

    return {
        "n_universe": len(univ), "n_current": len(cur), "n_selected": len(selected),
        "rules": cfg["rules"],
        "smallcap_rule": smallcap_rule,
        "largecap_candidates": [pick(u) for u in ranked_recent[:50] if u["code"] not in selected],
        "adds": [pick(u) for u in adds], "dels": [pick(u) for u in dels],
        "watch_keep": [pick(u) for u in watch_keep], "watch_new": [pick(u) for u in watch_new],
        "dropped_sectors": dropped,
        "sectors": {k: v for k, v in sorted(sectors.items(), key=lambda kv: -kv[1]["mcap"])},
        "all": [pick(u) for u in sorted(univ, key=lambda u: -u["avg_mcap"])],
    }

def run_krx_index(con, stocks, holdings, key, cfg, sector_etf_map, as_of=None, window=None):
    """KOSPI 200 / KOSDAQ 150 시뮬레이션"""
    win = window or next_cycle(key)
    as_of = as_of or latest_completed_date(con)
    review_as_of = min(as_of, win["ref_date"], win["period_end"])
    market_stats = period_stats(con, win["period_start"], win["period_end"], as_of)
    stats = adjust_review_periods(con, market_stats, win["period_start"], win["period_end"], as_of, load_review_events())
    # Keep completed-review price eligibility independent from a newer display
    # price being absent. Membership remains the explicit current snapshot; no
    # historical listing universe is invented here.
    review_prices = anchor_stocks(con, stocks, review_as_of) if as_of > review_as_of else None
    market_ranks = market_common_ranks(stocks, stats, cfg["market"])
    cur = {r["code"] for r in holdings[cfg["proxy"]]["rows"] if r.get("code")}
    curw = {c: round(w, 4) for c, w in adjusted_weights(holdings[cfg["proxy"]], stocks, {}).items()}
    univ = []
    review_rows = []
    missing_review_data = []
    excluded_gics_classification = []
    excluded = []
    for code, st in stocks.items():
        if st["market"] != cfg["market"] or not st["is_common"]:
            continue
        is_cur = code in cur
        review_st = st
        if review_prices is not None:
            review_st = dict(st, review_ready=st.get("universe_active", True)
                             and review_prices[code]["price_status"] == "current")
        ok, why = eligible(review_st, win["ref_date"], is_cur=is_cur)
        ps = stats.get(code)
        if not ok:
            if is_cur:
                excluded.append({"code": code, "name": st["name"], "why": why, "is_cur": True})
            continue
        if not ps or not ps["avg_mcap"] or not ps["avg_trdval"]:
            missing_review_data.append({"code": code, "name": st["name"],
                                        "why": "심사기간 시총·거래대금 관측 없음 또는 0; 대체값 생성 안 함"})
            continue
        sec, src = gics_sector(st, sector_etf_map if key == "kospi200" else {}, scheme=key)
        row = {"code": code, "name": st["name"], "sector": sec, "sector_src": src, "avg_mcap": ps["avg_mcap"],
                     "avg_trdval": ps["avg_trdval"], "n_days": ps["n"], "is_cur": is_cur, "cur_weight": curw.get(code),
                      "review_start": ps["first"], "review_end": ps["last"], "review_events": ps.get("review_events", []),
                      "market_mcap_rank": market_ranks.get(code),
                      "mktcap_now": st["mktcap"], "close": st["close"], "listing_date": st.get("listing_date"),
                      "price_as_of": st.get("price_as_of"), "price_status": st.get("price_status"), "universe_as_of": st.get("universe_as_of"),
                     "fif": FIF.get(code), "ret_period": ps.get("ret_period"),
                      "risk": ("급등(부적합 판정 위험)" if (ps.get("ret_period") or 0) >= 1.5 else None)}
        review_rows.append(row)
        if not sec:
            excluded_gics_classification.append({"code": code, "name": st["name"], "why": "GICS/WICS 분류 없음"})
            if is_cur:
                excluded.append({"code": code, "name": st["name"], "why": "산업군 미분류(WICS 없음)", "is_cur": True})
            continue
        univ.append(copy.deepcopy(row))
    recent = recent_mcap_stats(con, 15, review_as_of)
    for u in review_rows + univ:
        u["mcap15"] = recent.get(u["code"], {}).get("avg_mcap")
        u["mcap15_n_days"] = recent.get(u["code"], {}).get("n", 0)
    selection = select_krx_rows(univ, cur, cfg)
    return {
        "key": key, "name": cfg["name"], "proxy_etf": holdings[cfg["proxy"]]["etf_code"], "proxy_date": holdings[cfg["proxy"]]["date"],
        "window": win, "data_through": max((s["last"] for s in stats.values()), default=None),
        "review_as_of": review_as_of, "price_data_through": as_of,
        "review_universe_basis": "current_membership_with_review_date_prices",
        "classification": {"scheme": "GICS", "status": "reference_pending_krics", "expected_scheme": "KRICS",
                           "effective_date_status": "HOLD", "official_result": False},
        "excluded_current": excluded,
        "missing_review_data": missing_review_data,
        "excluded_gics_classification": excluded_gics_classification,
        "_classification_review_rows": review_rows,
        **selection,
    }


def load_official_results():
    """KRX 공표 확정 편출입: 적용일 → 지수별 편입·편출 목록."""
    path = DATA / "official_results.json"
    if not path.exists():
        return {}
    return {r["apply"]: r["indexes"] for r in json.loads(path.read_text(encoding="utf-8"))["reviews"]}


def official_result(index_result, review):
    """확정 편출입을 기본 예측(KRICS-A, 없으면 GICS)의 심사행에 덮어쓴 결과. 예측 결과는 바꾸지 않는다."""
    base = (index_result["classification_scenarios"].get("scenarios") or {}).get("A") or index_result
    adds = {r["code"]: r["name"] for r in review["adds"]}
    dels = {r["code"]: r["name"] for r in review["dels"]}
    rows = copy.deepcopy(base["all"])
    known = {r["code"] for r in rows}
    rows += [{"code": c, "name": n, "is_cur": c in dels} for c, n in {**adds, **dels}.items() if c not in known]
    sectors = defaultdict(lambda: {"n_univ": 0, "n_exist": 0, "n_sel": 0, "mcap": 0.0})
    for r in rows:
        for field in ("confidence", "conf_note", "note", "discretionary_action", "risk"):
            r.pop(field, None)
        r["status"] = "신규편입" if r["code"] in adds else "편출" if r["code"] in dels else "유지" if r.get("is_cur") else "미선정"
        s = sectors[r.get("sector") or "미분류"]
        s["n_univ"] += 1
        s["n_exist"] += int(bool(r.get("is_cur")))
        s["n_sel"] += int(r["status"] in ("유지", "신규편입"))
        s["mcap"] += r.get("avg_mcap") or 0
    return {**{k: copy.deepcopy(index_result[k]) for k in ("key", "name", "proxy_etf", "proxy_date", "window", "data_through", "n_current", "n_universe")},
            "n_selected": sum(r["status"] in ("유지", "신규편입") for r in rows), "rules": "KRX 공표 확정 구성",
            "official_result": True, "scenario_id": "OFFICIAL", "classification": {"scheme": "KRICS", "status": "official"},
            "adds": [r for r in rows if r["status"] == "신규편입"], "dels": [r for r in rows if r["status"] == "편출"],
            "watch_keep": [], "watch_new": [], "largecap_candidates": [], "dropped_sectors": [], "excluded_current": [],
            "sectors": dict(sorted(sectors.items(), key=lambda kv: -kv[1]["mcap"])), "all": rows}


def krx_skip_history(stocks, before_apply, data_dir=DATA):
    """규칙상 편입이었는데 KRX가 넣지 않은 종목: {지수: {코드: [회차]}}. 제외 사유는 공표되지 않는다."""
    out = {"kospi200": defaultdict(list), "kosdaq150": defaultdict(list)}
    path = data_dir / "backtest_june.json"   # 2026.06은 사전 예측 기록이 없어 같은 규칙의 재현 결과를 쓴다.
    if path.exists():
        codes = {s["name"]: c for c, s in stocks.items() if s["is_common"]}
        for key, result in json.loads(path.read_text(encoding="utf-8")).items():
            for name in result.get("adds_fp", []) if key in out else []:
                if name in codes:
                    out[key][codes[name]].append(result["review"][:7].replace(".", "-"))
    path = data_dir / "official_results.json"
    for review in json.loads(path.read_text(encoding="utf-8"))["reviews"] if path.exists() else []:
        if review["apply"] >= before_apply:
            continue
        for key in out:
            forecast = review["forecast"].get(key, {}).get(review["forecast"]["primary"].get(key))
            confirmed = {r["code"] for r in review["indexes"].get(key, {}).get("adds", [])}
            for row in forecast["adds"] if forecast else []:
                if row["code"] not in confirmed:
                    out[key][row["code"]].append(review["id"])
    return out


def flag_krx_skips(result, skipped):
    """편입 후보에 과거 KRX 미편입 이력을 붙이고, 편입 예상이면 확신도를 낮춘다."""
    for field in ("all", "adds", "watch_new", "largecap_candidates"):
        for row in result.get(field) or []:
            if not row.get("is_cur") and skipped.get(row["code"]):
                row["krx_skipped"] = skipped[row["code"]]
    for row in result["adds"]:
        if row.get("krx_skipped"):
            row["confidence"] = "低"
            row["conf_note"] = f"KRX 미편입 이력 {'·'.join(row['krx_skipped'])} · {row.get('conf_note') or ''}".rstrip(" ·")


def run_kospi100_50(k200_result, holdings):
    """KOSPI 100/50: 12월 정기심사에서 선정된 KOSPI200 구성종목 중 일평균시총 상위 100/50 (기존 120%/신규 80% 버퍼)"""
    pool = [u for u in k200_result["all"] if u["status"] and u["status"].startswith(("유지", "신규편입")) and u.get("avg_mcap")]
    pool.sort(key=lambda u: -u["avg_mcap"])
    out = {}
    for name, N, hk in (("kospi100", 100, "kospi100"),):
        cur = {r["code"] for r in holdings[hk]["rows"] if r.get("code")}
        sel = set()
        for i, u in enumerate(pool):
            rank = i + 1
            if u["code"] in cur:
                if rank <= N * 1.2:
                    sel.add(u["code"])
            elif rank <= N * 0.8:
                sel.add(u["code"])
        sel_list = [u for u in pool if u["code"] in sel]
        if len(sel_list) > N:   # 기존 우선
            extra = [u for u in reversed(sel_list) if u["code"] not in cur][: len(sel_list) - N]
            for u in extra:
                sel.discard(u["code"])
        elif len(sel_list) < N:
            for u in pool:
                if len(sel) >= N:
                    break
                if u["code"] in cur and u["code"] not in sel:
                    sel.add(u["code"])
        ranks = {u["code"]: i + 1 for i, u in enumerate(pool)}
        adds = [dict(u, k100_rank=ranks[u["code"]]) for u in pool if u["code"] in sel and u["code"] not in cur]
        dels = [dict(u, k100_rank=ranks.get(u["code"])) for u in pool if u["code"] in cur and u["code"] not in sel]
        dels += [{"code": c, "name": next((r["name"] for r in holdings[hk]["rows"] if r.get("code") == c), c), "k100_rank": None, "note": "KOSPI200 편출/심사제외"}
                 for c in cur if c not in ranks]
        out[name] = {"N": N, "adds": adds, "dels": dels, "n_current": len(cur), "proxy_date": holdings[hk]["date"],
                     "parent_source": {"key": "kospi200", "classification": k200_result["classification"]["scheme"],
                                       "scenario_id": k200_result.get("scenario_id"),
                                       "comparison_applied": k200_result["classification"]["scheme"] == "KRICS",
                                       "as_of": k200_result.get("data_through")},
                     "border": [dict(u, k100_rank=ranks[u["code"]], is_cur=u["code"] in cur) for u in pool[int(N * 0.7):int(N * 1.25)]]}
    return out


INTERMEDIATE_HOLDCO = {"402340": "000660"}   # SK스퀘어 → SK하이닉스 (공정위 중간지주회사; FnGuide TOP10 방법론: 자회사 동시 포함 시 중간지주 제외)


def run_topn(con, stocks, holdings, key, name, N, universe_filter, window_start, window_end, note, fif=None, prefilter_top=None, holdco_rule=False, as_of=None):
    """단순 시가총액(1개월 평균) 상위 N 선정형 지수 (FnGuide TOP10·반도체TOP10 등) 예측"""
    as_of = as_of or latest_completed_date(con)
    availability = review_availability({"period_start": window_start}, as_of)
    stats = period_stats(con, window_start, window_end, as_of) if availability == "ready" else {}
    cur = {r["code"]: r for r in holdings[key]["rows"] if r.get("code")}
    cands = []
    for code, st in stocks.items():
        if st.get("review_ready") is False or not st["is_common"] or code[0] == "9":
            continue
        if is_excluded_name(st["name"]):
            continue
        if not universe_filter(st):
            continue
        ps = stats.get(code)
        if not ps or not ps["avg_mcap"]:
            continue
        f = (fif or {}).get(code)
        cands.append({"code": code, "name": st["name"], "market": st["market"], "avg_mcap": ps["avg_mcap"], "n_days": ps["n"],
                      "mktcap_now": st["mktcap"], "is_cur": code in cur, "cur_weight": cur.get(code, {}).get("weight"),
                      "wics_mid": st.get("wics_mid"), "fif": f, "avg_float_mcap": ps["avg_mcap"] * (f if f else 1.0),
                      "price_as_of": st.get("price_as_of"), "price_status": st.get("price_status"), "universe_as_of": st.get("universe_as_of")})
    if fif is not None:
        cands.sort(key=lambda u: -u["avg_mcap"])
        if prefilter_top:
            cands = cands[:prefilter_top]
        cands.sort(key=lambda u: -u["avg_float_mcap"])
    else:
        cands.sort(key=lambda u: -u["avg_mcap"])
    for i, u in enumerate(cands):
        u["rank"] = i + 1
    if holdco_rule:
        top_codes = {u["code"] for u in cands[:N]}
        for hold, sub in INTERMEDIATE_HOLDCO.items():
            if hold in top_codes and sub in top_codes:
                for u in cands:
                    if u["code"] == hold:
                        u["excluded"] = "중간지주회사 제외(자회사 동시 편입)"
        cands = [u for u in cands if not u.get("excluded")] + [u for u in cands if u.get("excluded")]
    sel = {u["code"] for u in cands[:N]}
    adds = [u for u in cands[:N] if not u["is_cur"]]
    dels = [u for u in cands if u["is_cur"] and u["code"] not in sel]
    missing = [{"code": c, "name": r["name"], "cur_weight": r.get("weight"), "note": "유니버스 필터 밖(업종분류 상이 가능)"} for c, r in cur.items() if c not in {u["code"] for u in cands}]
    return {"key": key, "name": name, "N": N, "proxy_etf": holdings[key]["etf_code"], "proxy_date": holdings[key]["date"],
            "window": {"start": window_start, "end": window_end}, "data_through": max((s["last"] for s in stats.values()), default=None),
            "availability": availability,
            "note": ("심사기간 시작 전 · 편출입 예측 대기. " if availability == "pending_review" else "") + note,
            "top": cands[: N + 10], "adds": adds, "dels": dels, "cur_not_in_universe": missing if availability == "ready" else [],
            "current": [{"code": c, "name": r["name"], "weight": r.get("weight")} for c, r in cur.items()]}


def cap_monitor(holdings, etfs):
    """FnGuide 계열 수시 비중개편(30% 트리거) 모니터: 프록시 ETF PDF 상 상위종목 비중"""
    checks = {
        "fn_semitop10": {"name": "FnGuide 반도체 TOP10", "trigger": 0.30, "rule": "매 월말 T-4~T 5영업일 연속 특정종목 비중 30% 초과 → T종가 기준 비중 재계산, T+3 반영 (TOP2 각 25% 고정)"},
        "fn_aitop2": {"name": "FnGuide AI반도체 TOP2+", "trigger": 0.30, "rule": "종가 비중 3영업일 연속 30% 초과 시 25% 실링 재적용, T+3 반영"},
        "fn_ksemi": {"name": "FnGuide K-반도체", "trigger": 0.30, "rule": "정기변경월(6·12월) 제외 매월: 전월말 30% 초과 종목 존재 시 당월 만기일 종가로 25% 제한, D+2 반영"},
        "fn_defense": {"name": "FnGuide K-방위산업", "trigger": 0.30, "rule": "매월말 30% 초과 시 25% 초과분 배분, 익월 둘째 영업일부터 반영"},
        "fn_ship": {"name": "FnGuide 조선 TOP3 플러스", "trigger": 0.30, "rule": "종가 비중 3영업일 연속 30% 초과 → 25%, T+3 반영"},
        "fn_sobujang": {"name": "FnGuide AI 반도체 소부장", "trigger": 0.30, "rule": "매월말 30% 초과 + 투자자보호 필요 시 25% 실링, D+3 반영"},
        "fn_top10": {"name": "FnGuide TOP10", "trigger": None, "rule": "정기변경(3·9월) 시 25% 실링. 수시 캡 점검 없음"},
        "fn_top5plus": {"name": "FnGuide TOP 5 Plus", "trigger": None, "rule": "정기변경 시 25% 고정. 수시 점검 없음"},
        "kospi200_it": {"name": "KOSPI 200 정보기술", "trigger": None, "rule": "섹터지수 20% CAP, CAP Factor는 정기변경일(6·12월) 조정. 연계상품 운용 곤란 시 수시 조정 가능"},
        "valueup": {"name": "코리아 밸류업", "trigger": None, "rule": "15% 비중상한, 정기변경(6월) 시 적용"},
        "krx_semi": {"name": "KRX 반도체", "trigger": None, "rule": "KRX 섹터지수 CAP (방법론 참조), 연1회(9월) 정기변경"},
    }
    out = []
    for k, c in checks.items():
        h = holdings.get(k)
        if not h:
            continue
        rows = sorted([r for r in h["rows"] if r.get("weight") is not None], key=lambda r: -r["weight"])[:5]
        out.append({"key": k, "name": c["name"], "etf": h["etf_code"], "date": h["date"], "rule": c["rule"], "trigger": c["trigger"],
                    "top": [{"name": r["name"], "code": r.get("code"), "weight": r["weight"], "over": (c["trigger"] is not None and r["weight"] >= c["trigger"] * 100)} for r in rows]})
    return out


def ipo_monitor(con, stocks, as_of=None, official_float_history=None, formal_checks=None):
    """8.2: first 15 completed sessions; missing official float data means HOLD."""
    as_of = as_of or latest_completed_date(con)
    review_date = datetime.strptime(as_of, "%Y%m%d").date()
    out = []
    for mkt, top in (("KOSPI", 50), ("KOSDAQ", 30)):
        market = [s for s in stocks.values() if s["market"] == mkt and s["is_common"]
                  and s.get("universe_active", True)]
        for s in market:
            ld = s.get("listing_date")
            if not ld or s["code"][0] == "9" or is_excluded_name(s["name"]):
                continue
            listed = datetime.strptime(ld.replace("-", ""), "%Y%m%d").date()
            if not 0 <= (review_date - listed).days <= 120:
                continue
            assessment = assess_first15(con, s, market, as_of, top, official_float_history, formal_checks)
            ndays = con.execute("""SELECT COUNT(*) FROM daily WHERE code=? AND date BETWEEN ? AND ?
                                   AND date IN (SELECT date FROM daily GROUP BY date HAVING MAX(trdval)>0)""",
                                (s["code"], listed.strftime("%Y%m%d"), as_of)).fetchone()[0]
            if assessment["status"] == "HOLD":
                note = "보류: " + "; ".join(assessment["hold_reasons"])
            elif assessment["status"] == "NOT_ELIGIBLE":
                note = "첫 15일 평균 총시총 순위 또는 공식 평균 유동시총 기준 미달"
            else:
                note = "자료상 정량 조건 충족 후보 · 실제 편입 여부·시기는 KRX 재량이며 공식 확정 아님"
            out.append({"code": s["code"], "name": s["name"], "market": mkt, "listing_date": ld, "days_listed": ndays,
                        "price_as_of": s.get("price_as_of"), "price_status": s.get("price_status"),
                        "universe_as_of": s.get("universe_as_of"), "mktcap": s.get("mktcap"),
                        **assessment, "rank": assessment["rank15"], "mcap15": assessment["avg_mcap15"], "note": note})
    return sorted(out, key=lambda x: (x["rank15"] is None, x["rank15"] or float("inf"), x["code"]))


def msci_watch(stocks, holdings, usdkrw, fif=None, fx_quality=None, now=None):
    """MSCI Korea 표준지수 편입 후보 (참고용): 비구성 대형주. 기준: GIMI 2.3.2 EM Global Minimum Size Range 및 시장별 컷오프 (공식 컷오프는 리뷰 시점 산정)"""
    cur = {r["code"] for r in holdings["msci_korea"]["rows"] if r.get("code")}
    if not usable_fx(usdkrw, fx_quality or {}, now):
        return {"availability": "unavailable", "reason": "검증된 출처·관측시각의 환율이 없어 MSCI 계산을 보류합니다.",
                "candidates": [], "smallest_current": [], "em_min_full_usd_bn": 3.94, "usdkrw": None,
                "n_current": len(cur), "proxy_date": holdings["msci_korea"]["date"]}
    em_min_full = 3_940_000_000 * usdkrw     # USD 3.94bn (May 2026 GIMI, EM Standard 하한 0.5×)
    out = []
    for s in stocks.values():
        if s.get("review_ready") is False or not s["is_common"] or s["code"] in cur or not s.get("mktcap"):
            continue
        if is_excluded_name(s["name"]) or s["code"][0] == "9":
            continue
        if s["mktcap"] >= em_min_full * 0.8:
            f = (fif or {}).get(s["code"])
            out.append({"code": s["code"], "name": s["name"], "market": s["market"], "mktcap": s["mktcap"], "mktcap_usd_bn": s["mktcap"] / usdkrw / 1e9,
                         "fif": f, "float_usd_bn": (s["mktcap"] * f / usdkrw / 1e9) if f else None,
                        "price_as_of": s.get("price_as_of"), "price_status": s.get("price_status"), "universe_as_of": s.get("universe_as_of"),
                        "listing_date": s.get("listing_date"), "note": "풀시총 ≥ EM 최소규모 0.8배. 유동시총(추정FIF)·외국인한도 요건은 별도"})
    out.sort(key=lambda x: -x["mktcap"])
    # 기존 구성종목 중 소형 (편출 후보 참고)
    small = sorted([{"code": r["code"], "name": r["name"], "weight": r.get("weight"), "mktcap": stocks.get(r["code"], {}).get("mktcap"),
                     "price_as_of": stocks[r["code"]].get("price_as_of"), "price_status": stocks[r["code"]].get("price_status")}
                    for r in holdings["msci_korea"]["rows"] if r.get("code") and stocks.get(r["code"])], key=lambda x: (x["mktcap"] or 0))[:12]
    return {"availability": "ready", "candidates": out[:25], "smallest_current": small, "em_min_full_usd_bn": 3.94, "usdkrw": usdkrw,
            "n_current": len(cur), "proxy_date": holdings["msci_korea"]["date"]}


def fetch_usdkrw(previous=None, now=None):
    """관측 환율과 출처를 반환. 수집 실패 시 마지막 저장값과 원래 기준시각을 보존."""
    previous = previous or {}
    try:
        import requests
        # 2026-10 m.stock.naver.com 경로가 404로 바뀜 → api.stock.naver.com (값은 exchangeInfo 아래)
        r = requests.get("https://api.stock.naver.com/marketindex/exchange/FX_USDKRW", headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        r.raise_for_status()
        payload = r.json()["exchangeInfo"]
        value = float(str(payload.get("closePrice")).replace(",", ""))
        if not math.isfinite(value) or value <= 0:
            raise ValueError("환율이 유효한 양수가 아닙니다")
        quality = {"status": "ok", "as_of": payload.get("localTradedAt") or payload.get("tradeDateTime"),
                   "source": "Naver FX_USDKRW", "fetched_at": korea_now(now).isoformat(timespec="seconds")}
        if not usable_fx(value, quality, now):
            raise ValueError("환율 관측시각을 검증할 수 없습니다")
        return value, quality
    except (ImportError, ValueError, TypeError, KeyError, OSError) as exc:
        error = type(exc).__name__
    except Exception as exc:
        # requests 예외도 기록하되 인증정보 등이 섞인 전체 응답은 저장하지 않는다.
        error = type(exc).__name__
    value = previous.get("usdkrw")
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value <= 0:
        return None, {"status": "unavailable", "as_of": None, "source": None, "fetched_at": None, "error": error}
    old_fx = previous.get("data_quality", {}).get("fx", {})
    verified = usable_fx(value, old_fx, now)
    return value, {"status": "fallback" if verified else "unverified_fallback", "as_of": old_fx.get("as_of"),
                   "source": old_fx.get("source") or "legacy analysis (unverified)",
                   "fetched_at": old_fx.get("fetched_at"), "error": error}


def tracking_aum(etfs, keys):
    """BM 문자열 키워드로 ETF 추종 AUM 합계(억원)"""
    tot = 0.0
    lst = []
    for e in etfs:
        bm = (e.get("bm") or "")
        if any(k in bm for k in keys):
            a = e.get("aum_eok") or 0
            tot += a
            lst.append({"code": e["code"], "name": e["name"], "bm": bm, "aum_eok": a})
    return tot, lst


def main():
    con, stocks, meta, holdings, etfs = load()
    now = korea_now()
    today = now.date()
    as_of = latest_completed_date(con, now)
    universe_codes, universe_quality = current_universe(con, stocks, meta)
    if universe_quality["status"] == "unavailable":
        raise ValueError("현재 유니버스 기록을 확인할 수 없습니다. 이전 분석을 보존하고 검증된 수집을 기다립니다.")
    stocks = anchor_stocks(con, stocks, as_of, current=True, metadata=meta)
    security_quality = metadata_quality(DATA / "security_types.json", stocks, universe_codes, now,
                                        meta.get("security_types_quality"))
    windows = review_windows(today)
    previous_path = DATA / "analysis.json"
    previous = json.loads(previous_path.read_text(encoding="utf-8")) if previous_path.exists() else {}
    sector_etf_map = {}
    for k in K200_SECTOR_ETF:
        for r in holdings.get(k, {}).get("rows", []):
            if r.get("code"):
                sector_etf_map[r["code"]] = k
    usdkrw, fx_quality = fetch_usdkrw(previous, now)
    fif = implied_float(holdings, stocks)
    FIF.update(fif)

    cfg_k200 = dict(name="KOSPI 200", proxy="kospi200", market="KOSPI", N=200, cum=0.85, liq=0.85, keep_buf=1.10, new_buf=0.90,
                    rules="산업군(GICS 참고 10개)별 일평균시총 누적 85% & 거래대금 순위 산업군 심사대상 85% 이내 → 기존 110%/신규 90% 버퍼 → 200종목 조정")
    cfg_kq150 = dict(name="KOSDAQ 150", proxy="kosdaq150", market="KOSDAQ", N=150, cum=0.60, liq=0.80, keep_buf=1.20, new_buf=0.80,
                     sector_min_share=0.01, small_cap_exclusion=True,
                     rules="산업군(GICS 참고 11개, 시총 1% 미만 산업군 제외)별 누적 60% & 거래대금 순위 80% 이내 → 기존 120%/신규 80% 버퍼 → 150종목 조정 → 소형주 300위 초과 재량제외 적용 추정")
    k200 = run_krx_index(con, stocks, holdings, "kospi200", cfg_k200, sector_etf_map, as_of, windows["kospi200"])
    kq150 = run_krx_index(con, stocks, holdings, "kosdaq150", cfg_kq150, {}, as_of, windows["kosdaq150"])
    krics_mapping, krics_error = load_mapping(DATA / "krics_mapping.json")
    krics_collection = load_collection_status(DATA / "krics_collection.json")
    for index_result, config in ((k200, cfg_k200), (kq150, cfg_kq150)):
        review_rows = index_result.pop("_classification_review_rows")
        index_result["classification_scenarios"] = classification_comparison(
            index_result, config, krics_mapping, select_krx_rows, load_error=krics_error, review_rows=review_rows,
            snapshot_now=now, collection_status=krics_collection)
    kq150["small_cap_policy"] = "applied"
    kq150["smallcap_scenarios"] = gics_smallcap_comparison(kq150, cfg_kq150, select_krx_rows)
    # 12월 정기변경은 심사기준일(10/30) KRICS 분류로 심사한다. 비교가 준비되면 KRICS-A가 기본 예상이다.
    for index_result in (k200, kq150):
        index_result["primary_scenario"] = "A" if index_result["classification_scenarios"]["status"] == "ready" else "GICS"
    for index_result in (k200, kq150):
        skipped = krx_skip_history(stocks, index_result["window"]["apply"])[index_result["key"]]
        comparison = index_result["classification_scenarios"]
        variants = [index_result, *index_result.get("smallcap_scenarios", {}).values(), *comparison.get("scenarios", {}).values()]
        variants += [v for scenarios in comparison.get("smallcap_scenarios", {}).values() for v in scenarios.values()]
        for variant in {id(v): v for v in variants}.values():   # 같은 결과 객체가 두 경로로 들어온다
            flag_krx_skips(variant, skipped)
    # KRX가 결과를 공표한 회차는 확정 구성이 기본이다. 예측(GICS·KRICS-A·B)은 비교용으로 그대로 둔다.
    official = load_official_results()
    for index_result in (k200, kq150):
        review = official.get(index_result["window"]["apply"], {}).get(index_result["key"])
        if review:
            index_result["official"] = official_result(index_result, review)
            index_result["primary_scenario"] = "OFFICIAL"
    k200_primary = k200.get("official") or (k200["classification_scenarios"]["scenarios"]["A"] if k200["primary_scenario"] == "A" else k200)
    k100 = run_kospi100_50(k200_primary, holdings)

    top_cycle = next_cycle("fn_top10", today)
    semi_cycle = next_cycle("fn_semitop10", today)
    # FnGuide TOP10: 최근 20영업일 평균, 반도체 TOP10: 선정 전월 평균.
    top10 = run_topn(con, stocks, holdings, "fn_top10", "FnGuide TOP10 (TIGER 코리아TOP10)", 10,
                     lambda st: True, top_cycle["period_start"], top_cycle["period_end"],
                     f"선정기준일 {top_cycle['ref_date']} → {top_cycle['apply']} 적용(일정 규칙 기반). 최근 20영업일 평균시총 × 추정FIF (ETF 비중 역산, 공식 선정 결과 아님)",
                     fif=fif, prefilter_top=100, holdco_rule=True, as_of=as_of)
    semi10 = run_topn(con, stocks, holdings, "fn_semitop10", "FnGuide 반도체 TOP10 (TIGER 반도체TOP10)", 10,
                      lambda st: (st.get("wics_mid") or "") == "반도체와반도체장비", semi_cycle["period_start"], semi_cycle["period_end"],
                      f"선정 {semi_cycle['ref_date']}(1개월 평균) → {semi_cycle['apply']} 적용(일정 규칙 기반). FICS 반도체 ≈ WICS 반도체와반도체장비 근사", as_of=as_of)
    top10["window"].update(top_cycle)
    semi10["window"].update(semi_cycle)
    # 추종 AUM
    aum_k200, lst_k200 = tracking_aum(etfs, ["코스피 200", "KOSPI 200"])
    aum_kq150, lst_kq150 = tracking_aum(etfs, ["코스닥 150"])

    warnings = []
    departed = [c for c, s in stocks.items() if s["is_common"] and c not in universe_codes]
    missing = [c for c in universe_codes if stocks[c]["is_common"] and not stocks[c]["review_ready"]]
    if departed:
        warnings.append(f"현재 유니버스 밖 {len(departed)}종목은 심사에서 제외하고 과거 기록을 보존했습니다.")
    if missing:
        warnings.append(f"현재 유니버스 기준일 가격 누락 {len(missing)}종목: {', '.join(sorted(missing))}; 심사 제외·보유 시 수급 보류")
    raw_latest = con.execute("SELECT MAX(date) FROM daily").fetchone()[0]
    if raw_latest and raw_latest > as_of:
        warnings.append(f"미완료 또는 전 시장 거래대금 0인 시세를 제외하고 {as_of} 완료 시세로 계산했습니다.")
    if as_of < completed_session_date(now).strftime("%Y%m%d"):
        warnings.append(f"최근 완료 거래일 시세가 없어 {as_of} 데이터를 사용합니다.")
    if k200["classification_scenarios"].get("classification_cache_used"):
        warnings.append(f"KRICS 분류: 오늘 수집본이 없어 {k200['classification_scenarios']['current_snapshot_date']} 검증 수집본을 사용합니다.")
    if fx_quality["status"] != "ok":
        warnings.append("환율 수집 실패: 검증된 이전 환율과 원래 관측시각을 사용합니다." if fx_quality["status"] == "fallback"
                        else "환율 출처·관측시각을 검증할 수 없어 MSCI 계산을 보류합니다.")
    for item in (top10, semi10):
        if item["availability"] == "pending_review":
            warnings.append(f"{item['name']}: 다음 심사기간 시작 전이므로 편출입 예측을 대기합니다.")
    if today.year not in CALENDAR_YEARS or any(w["calendar_coverage"] == "partial" for w in (windows["kospi200"], top_cycle, semi_cycle)) or (today + timedelta(days=300)).year not in CALENDAR_YEARS:
        warnings.append("일부 일정은 등록 휴장일 범위(2026~2027)를 벗어납니다. 공식 거래소 일정 확인이 필요합니다.")
    warnings.extend(security_quality["warnings"])
    result = {
        "generated": now.strftime("%Y-%m-%d %H:%M"),
        "market_updated": meta.get("updated"), "last_daily": as_of, "usdkrw": usdkrw,
        "data_quality": {"status": "warning" if warnings else "ok", "warnings": warnings,
                         "as_of": datetime.strptime(as_of, "%Y%m%d").date().isoformat(), "fx": fx_quality,
                         "security_types": security_quality,
                         "universe": {k: v for k, v in universe_quality.items() if k != "codes"}
                                     | {"scope": "current_snapshot", "price_as_of": as_of}},
        "stock_data": {c: {"name": s["name"], "price_as_of": s["price_as_of"], "price_status": s["price_status"],
                           "universe_active": s["universe_active"], "universe_as_of": s["universe_as_of"], "review_ready": s["review_ready"]}
                       for c, s in stocks.items() if s["is_common"]},
        "kospi200": k200, "kosdaq150": kq150, "kospi100": k100.get("kospi100"),
        "fn_top10": top10, "fn_semitop10": semi10,
        "cap_monitor": cap_monitor(holdings, etfs),
        "ipo_monitor": ipo_monitor(con, stocks, as_of),
        "msci": msci_watch(stocks, holdings, usdkrw, fif, fx_quality, now),
        "tracking_aum": {"kospi200": {"total_eok": aum_k200, "etfs": sorted(lst_k200, key=lambda x: -x["aum_eok"])},
                         "kosdaq150": {"total_eok": aum_kq150, "etfs": sorted(lst_kq150, key=lambda x: -x["aum_eok"])}},
        "events": events_upcoming(today, 300),
        "fif": {k: round(v, 3) for k, v in fif.items()},
    }
    (DATA / "analysis.json").write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    try:
        from krics_history import save_last_good
        save_last_good(result, DATA / "krics_last_good.json")
    except (OSError, ValueError, TypeError, KeyError):
        print("KRICS 마지막 정상 결과 보존 확인 필요; 이전 이력은 최신 값으로 덮어쓰지 않습니다.")
    print(f"KOSPI200: univ={k200['n_universe']} cur={k200['n_current']} sel={k200['n_selected']} adds={len(k200['adds'])} dels={len(k200['dels'])}")
    print("  adds:", [(u['name'], u['sector'], round(u['rank_ratio'] or 0, 2)) for u in k200['adds']])
    print("  dels:", [(u['name'], u['sector'], round(u['rank_ratio'] or 0, 2), u['status']) for u in k200['dels']])
    print("  excluded current:", k200['excluded_current'])
    print(f"KOSDAQ150: univ={kq150['n_universe']} cur={kq150['n_current']} sel={kq150['n_selected']} adds={len(kq150['adds'])} dels={len(kq150['dels'])} dropped={kq150['dropped_sectors']}")
    print("  adds:", [(u['name'], u['sector'], round(u['rank_ratio'] or 0, 2)) for u in kq150['adds']])
    print("  dels:", [(u['name'], u['sector'], round(u['rank_ratio'] or 0, 2), u['status']) for u in kq150['dels']])
    print("  excluded current:", kq150['excluded_current'])
    print("KOSPI100 adds/dels:", [u['name'] for u in k100['kospi100']['adds']], [u['name'] for u in k100['kospi100']['dels']])
    print("FnGuide TOP10 adds/dels:", [u['name'] for u in top10['adds']], [u['name'] for u in top10['dels']])
    print("반도체TOP10 adds/dels:", [u['name'] for u in semi10['adds']], [u['name'] for u in semi10['dels']])
    print("IPO monitor:", [(x['name'], x['rank']) for x in result['ipo_monitor'][:8]])
    print("saved data/analysis.json")


if __name__ == "__main__":
    main()
