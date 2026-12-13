#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
execute_gathering.py - 재고 보충 자동 채집 실행 및 모니터링 공용 스크립트

기능:
    - target_gathering.md (또는 target.md) 역순 우선순위(Bottom-up) 및 타 캐릭터 보유 여부(10개 이상) 점검
    - alternative.md 동적 파싱을 통한 대체/선행 채집 규칙 자동 실행 (선행 아이템 재고 무관 1개 이상 채집 후 목표 채집)
    - 채집 도구 및 생활 스킬 레벨 사전 확인 (get_gatherable_items)
    - 인벤토리 무게 한도 실시간 점검 (98% 초과 시 안전 중단)
    - 백그라운드 채집 실행 및 목표 달성 시 stop_action 재시도 포함 즉시 중단
    - 모달 방해(blocked) 시 최대 3회 재시도 및 오류 처리
    - 채집 완료 후 캐릭터 인벤토리 CSV/MD 데이터 자동 동기화

사용 예시:
    python scripts/execute_gathering.py --char-name Saki
    python scripts/execute_gathering.py --char-name 아미나 --single-item "양털" --single-count 100
    python scripts/execute_gathering.py --char-name 아미나 --single-item "상급 통나무" --single-gain 10
"""

import argparse
import base64
import csv
import datetime
import glob
import json
import os
import re
import subprocess
import sys
import threading
import time


def resolve_cli_path(cli_path_arg, data_dir):
    if cli_path_arg and os.path.exists(cli_path_arg):
        return cli_path_arg
    env_file = os.path.join(data_dir, "environments.json")
    if os.path.exists(env_file):
        try:
            with open(env_file, "r", encoding="utf-8") as f:
                env_data = json.load(f)
                cli = env_data.get("paths", {}).get("cli")
                if cli and os.path.exists(cli):
                    return cli
        except Exception:
            pass
    path_file = os.path.join(data_dir, "path.txt")
    if os.path.exists(path_file):
        with open(path_file, "r", encoding="utf-8") as f:
            line = f.readline().strip()
            if line and os.path.exists(line):
                return line
    default_cli = r"C:\Nexon\MabinogiMobile\MabinogiMobile_CLI.exe"
    if os.path.exists(default_cli):
        return default_cli
    raise FileNotFoundError(
        "CLI 도구 경로를 찾을 수 없습니다. --cli-path 인자를 전달하거나 data/environments.json을 확인하십시오."
    )


def run_cli_cmd(cli_path, cmd, body=None, data_dir=None):
    args = [cli_path, cmd]
    if body is not None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        b64 = base64.b64encode(payload).decode("ascii")
        args.append(f"base64:{b64}")
    res = subprocess.run(args, capture_output=True, text=True, encoding="utf-8")
    
    parsed = None
    if res.stdout and res.stdout.strip():
        try:
            parsed = json.loads(res.stdout)
        except Exception:
            pass
            
    if parsed is None:
        resp_path = os.path.expandvars(r"%LOCALAPPDATA%\MabinogiMobileCLI\last-response.json")
        if os.path.exists(resp_path):
            try:
                with open(resp_path, "r", encoding="utf-8") as f:
                    parsed = json.load(f)
            except Exception:
                pass

    if data_dir and parsed is not None:
        resp_dir = os.path.join(data_dir, "response")
        os.makedirs(resp_dir, exist_ok=True)
        resp_file = os.path.join(resp_dir, f"{cmd}.json")
        try:
            with open(resp_file, "w", encoding="utf-8") as f:
                json.dump(parsed, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    return parsed or {}


def send_chat_message(cli_path, message, data_dir=None):
    b64_str = base64.b64encode(message.encode("utf-8")).decode("ascii")
    arg = f"base64:{b64_str}"
    res = subprocess.run([cli_path, "write_chat", arg], capture_output=True, text=True, encoding="utf-8")
    parsed = None
    if res.stdout and res.stdout.strip():
        try:
            parsed = json.loads(res.stdout)
        except Exception:
            pass
    if data_dir and parsed is not None:
        resp_dir = os.path.join(data_dir, "response")
        os.makedirs(resp_dir, exist_ok=True)
        resp_file = os.path.join(resp_dir, "write_chat.json")
        try:
            with open(resp_file, "w", encoding="utf-8") as f:
                json.dump(parsed, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
    return parsed or {}


def get_current_items(cli_path, data_dir=None):
    res = run_cli_cmd(cli_path, "get_items", data_dir=data_dir)
    if isinstance(res, list):
        return res
    if isinstance(res, dict) and "items" in res:
        return res["items"]
    return []


def get_inventory_weight(cli_path, data_dir=None):
    return run_cli_cmd(cli_path, "get_inventory", data_dir=data_dir)


def get_activity_status(cli_path, data_dir=None):
    return run_cli_cmd(cli_path, "get_activity", data_dir=data_dir)


def get_gatherable_list(cli_path, data_dir=None):
    res = run_cli_cmd(cli_path, "get_gatherable_items", data_dir=data_dir)
    if isinstance(res, list):
        return res
    if isinstance(res, dict) and "items" in res:
        return res["items"]
    return []


def parse_targets(target_file_path):
    targets = []
    if not os.path.exists(target_file_path):
        return targets
    with open(target_file_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if "|" in line:
                parts = [p.strip() for p in line.split("|") if p.strip()]
                if len(parts) >= 3 and parts[2].isdigit():
                    targets.append((parts[0], parts[1], int(parts[2])))
                elif len(parts) == 2 and parts[1].isdigit():
                    targets.append(("", parts[0], int(parts[1])))
    return targets


def parse_alternative_rules(alt_file_path):
    """
    data/alternative.md의 마크다운 표에서 대체/선행 채집 규칙을 동적으로 파싱합니다.

    테이블 형식:
        | 목표 아이템 | 채집 순서 | (선택) 비고 |
        | 상급 통나무 | 라벤더 꽃 -> 상급 통나무 | ... |

    반환 형식:
        {
            "상급 통나무": {
                "steps": ["라벤더 꽃", "상급 통나무"],
                "prerequisites": ["라벤더 꽃"],
                "final_item": "상급 통나무",
                "raw": "라벤더 꽃 -> 상급 통나무",
            },
            ...
        }
    """
    rules = {}
    if not alt_file_path or not os.path.exists(alt_file_path):
        return rules

    header_keywords = {"목표 아이템", "목표아이템", "대상 아이템", "아이템명", "target", "item"}

    with open(alt_file_path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or "|" not in line:
                continue

            parts = [p.strip() for p in line.split("|")]
            if parts and parts[0] == "":
                parts = parts[1:]
            if parts and parts[-1] == "":
                parts = parts[:-1]
            if len(parts) < 2:
                continue

            # 구분선(| :--- | :--- |) 및 헤더 행 제외
            if all(re.fullmatch(r"[:\-\s]+", p) for p in parts if p):
                continue
            if parts[0].strip().lower() in header_keywords:
                continue

            target_name = parts[0].strip()
            seq_str = parts[1].strip()
            if not target_name or not seq_str:
                continue

            steps = [s.strip() for s in re.split(r"->|→", seq_str) if s.strip()]
            if not steps:
                continue

            if len(steps) == 1:
                if steps[0] == target_name:
                    continue
                prerequisites = []
                final_item = steps[0]
            else:
                prerequisites = steps[:-1]
                final_item = steps[-1]

            rules[target_name] = {
                "steps": steps,
                "prerequisites": prerequisites,
                "final_item": final_item,
                "raw": " -> ".join(steps),
            }

    return rules


def normalize_category_alias(cat_str):
    """사용자 친화적 카테고리 별칭(예: 요리 재료 -> 식재료, 목공 재료 -> 목재) 정규화"""
    s = cat_str.strip()
    alias_map = {
        "요리": "식재료",
        "요리재료": "식재료",
        "요리 재료": "식재료",
        "식자재": "식재료",
        "목공": "목재",
        "목공재료": "목재",
        "목공 재료": "목재",
        "나무": "목재",
        "대장": "금속",
        "광석": "금속",
        "금속 재료": "금속",
        "방직": "옷감",
        "천": "옷감",
        "옷감 재료": "옷감",
        "약품": "공통",
        "허브": "공통",
    }
    return alias_map.get(s, s)


def apply_target_filters(
    targets,
    priority_order="bottom-up",
    exclude_categories=None,
    exclude_items=None,
    priority_categories=None,
    priority_items=None,
    deprioritize_categories=None,
    deprioritize_items=None,
):
    """
    목표 목록에 대해 기본 정렬(bottom-up / top-down) 후,
    특정 카테고리/아이템 제외 및 우선순위 최상단/최하단 배치 로직을 적용하여 (item_name, target_cnt) 리스트 반환
    """
    excl_cats = {normalize_category_alias(c) for c in (exclude_categories or []) if c.strip()}
    excl_items = {i.strip() for i in (exclude_items or []) if i.strip()}
    prio_cats = [normalize_category_alias(c) for c in (priority_categories or []) if c.strip()]
    prio_items = [i.strip() for i in (priority_items or []) if i.strip()]
    low_cats = [normalize_category_alias(c) for c in (deprioritize_categories or []) if c.strip()]
    low_items = [i.strip() for i in (deprioritize_items or []) if i.strip()]

    # 1. 제외 필터링
    filtered = []
    for cat, name, cnt in targets:
        norm_cat = normalize_category_alias(cat)
        if norm_cat in excl_cats or cat in excl_cats or name in excl_items:
            continue
        filtered.append((norm_cat, name, cnt))

    # 2. 기본 우선순위 정렬 (bottom-up이면 역순)
    ordered = list(reversed(filtered)) if priority_order == "bottom-up" else list(filtered)

    # 3. 최우선(앞쪽) 및 후순위(뒤쪽) 아이템/카테고리 재배치 (내부 상대 순서는 유지)
    if prio_items or prio_cats or low_items or low_cats:
        high_prio = []
        normal_prio = []
        low_prio = []
        for cat, name, cnt in ordered:
            if name in prio_items or cat in prio_cats:
                high_prio.append((cat, name, cnt))
            elif name in low_items or cat in low_cats:
                low_prio.append((cat, name, cnt))
            else:
                normal_prio.append((cat, name, cnt))
        ordered = high_prio + normal_prio + low_prio

    return [(name, cnt) for _, name, cnt in ordered]


def get_character_update_info(data_dir, server_name, char_name):
    """
    캐릭터의 최종 갱신 일시를 파싱하여 datetime 객체 및 일시 문자열 반환.
    우선순위:
    1. data/characters/(서버)_(캐릭터).md 내 '**최종 갱신 일시**'
    2. data/characters/README.md 표 내 해당 캐릭터 행의 최종 갱신 일시
    3. 인벤토리 CSV 파일의 수정 시각 (mtime)
    """
    char_dir = os.path.join(data_dir, "characters")
    if not os.path.exists(char_dir):
        char_dir = data_dir

    md_candidates = [
        os.path.join(char_dir, f"{server_name}_{char_name}.md"),
        os.path.join(char_dir, f"{char_name}.md"),
    ]
    for f in glob.glob(os.path.join(char_dir, "*.md")):
        fname = os.path.basename(f).lower()
        if fname in [f"{server_name.lower()}_{char_name.lower()}.md", f"{char_name.lower()}.md"]:
            if f not in md_candidates:
                md_candidates.insert(0, f)

    for md_path in md_candidates:
        if os.path.exists(md_path):
            try:
                with open(md_path, "r", encoding="utf-8") as f:
                    content = f.read()
                m = re.search(r"\*\*최종 갱신 일시\*\*:\s*([0-9]{4}-[0-9]{2}-[0-9]{2}(?:\s+[0-9]{2}:[0-9]{2}(?::[0-9]{2})?)?)", content)
                if m:
                    date_str = m.group(1).strip()
                    fmt = "%Y-%m-%d %H:%M" if " " in date_str else "%Y-%m-%d"
                    return datetime.datetime.strptime(date_str, fmt), date_str
            except Exception:
                pass

    readme_path = os.path.join(char_dir, "README.md")
    if os.path.exists(readme_path):
        try:
            with open(readme_path, "r", encoding="utf-8") as f:
                for line in f:
                    if "|" in line:
                        parts = [p.strip() for p in line.split("|") if p.strip()]
                        if len(parts) >= 7 and parts[0].strip().lower() == char_name.lower():
                            date_str = parts[6].strip()
                            fmt = "%Y-%m-%d %H:%M" if " " in date_str else "%Y-%m-%d"
                            return datetime.datetime.strptime(date_str, fmt), date_str
        except Exception:
            pass

    csv_candidates = [
        os.path.join(char_dir, f"{server_name}_{char_name}_inventory.csv"),
        os.path.join(char_dir, f"{char_name}_inventory.csv"),
    ]
    for c in csv_candidates:
        if os.path.exists(c):
            mtime = os.path.getmtime(c)
            dt = datetime.datetime.fromtimestamp(mtime)
            return dt, dt.strftime("%Y-%m-%d %H:%M")

    return None, None


def load_other_character_stocks(data_dir, current_char, server_name):
    char_dir = os.path.join(data_dir, "characters")
    if not os.path.exists(char_dir):
        char_dir = data_dir

    csv_files = glob.glob(os.path.join(char_dir, "*.csv"))
    if char_dir != data_dir:
        csv_files.extend(glob.glob(os.path.join(data_dir, "*.csv")))

    other_stocks = {}
    for csv_file in set(csv_files):
        fname = os.path.basename(csv_file)
        if "bank_all" in fname:
            continue
        match = re.search(rf"{server_name}_(.*?)\_(inventory|bank)\.csv", fname, re.IGNORECASE)
        if not match:
            match = re.search(r"(.*?)_(inventory|bank)\.csv", fname, re.IGNORECASE)
        if match:
            cname = match.group(1).strip()
            if cname.lower() == current_char.lower():
                continue
            if cname not in other_stocks:
                other_stocks[cname] = {}
            with open(csv_file, "r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    name = row.get("DisplayName", "").strip()
                    cnt = int(row.get("Count", 0)) if row.get("Count") else 0
                    if name:
                        other_stocks[cname][name] = other_stocks[cname].get(name, 0) + cnt
    return other_stocks


def stop_action(cli_path, data_dir=None):
    print("[*] 채집 중단 명령(stop_action) 전송...", flush=True)
    return run_cli_cmd(cli_path, "stop_action", data_dir=data_dir)


def check_custom_chat_rule(data_dir):
    custom_rule_file = os.path.join(data_dir, "workflows_custom.md")
    if os.path.exists(custom_rule_file):
        try:
            with open(custom_rule_file, "r", encoding="utf-8") as f:
                content = f.read()
                if "채집 전" in content and "채팅으로 입력한다" in content:
                    return True
        except Exception:
            pass
    return False


def sync_after_gathering(cli_path, data_dir, char_name, server_name):
    """채집 완료 후 캐릭터 인벤토리/금고 CSV 및 MD 갱신"""
    print("[*] 채집 결과 인벤토리 및 캐릭터 정보 갱신 중...", flush=True)
    char_dir = os.path.join(data_dir, "characters")
    os.makedirs(char_dir, exist_ok=True)

    items_data = get_current_items(cli_path, data_dir=data_dir)
    inv, bank, bank_all = [], [], []
    for it in items_data:
        loc = it.get("Location")
        if loc in ["inventory", "bag", "gathered", "cooked"]:
            inv.append(it)
        elif loc == "character_storage" or loc == "bank":
            bank.append(it)
        elif loc in ["account_storage", "account_bank", "bank_all"]:
            bank_all.append(it)

    fieldnames = ["Location", "DisplayName", "Category", "CategoryDisplayName", "Count", "IsLocked"]

    def write_csv(filename, data):
        path = os.path.join(char_dir, filename)
        with open(path, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            for r in data:
                writer.writerow({
                    "Location": r.get("Location", ""),
                    "DisplayName": r.get("DisplayName", ""),
                    "Category": r.get("Category", ""),
                    "CategoryDisplayName": r.get("CategoryDisplayName", ""),
                    "Count": r.get("Count", 1),
                    "IsLocked": r.get("IsLocked", False)
                })

    write_csv(f"{server_name}_{char_name}_inventory.csv", inv)
    write_csv(f"{server_name}_{char_name}_bank.csv", bank)
    write_csv(f"{server_name}_bank_all.csv", bank_all)

    # Update individual character MD timestamp
    md_path = os.path.join(char_dir, f"{server_name}_{char_name}.md")
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    if os.path.exists(md_path):
        with open(md_path, "r", encoding="utf-8") as f:
            c = f.read()
        c = re.sub(r"\*\*최종 갱신 일시\*\*: .*", f"**최종 갱신 일시**: {now_str}", c)
        with open(md_path, "w", encoding="utf-8") as f:
            f.write(c)


def run_gathering_step(
    cli_path,
    data_dir,
    gather_item,
    monitor_item,
    target_total_count,
    start_count,
    poll_interval=2.0,
    stop_retry_interval=1.5,
    max_stop_retries=20,
    step_label="채집",
):
    """
    단일 execute_gathering 호출을 백그라운드 스레드로 실행하고,
    실시간으로 monitor_item 수량을 감시하다가 target_total_count 도달 시
    stop_action이 정상 수락되거나 작업이 종료될 때까지 재시도하며 중단합니다.
    """
    gather_res = [None]
    target_reached = [False]

    def do_gather():
        res = run_cli_cmd(cli_path, "execute_gathering", {"displayName": gather_item}, data_dir=data_dir)
        gather_res[0] = res

    g_thread = threading.Thread(target=do_gather)
    g_thread.start()

    stop_attempts = 0
    stop_confirmed = False

    # 실시간 모니터링 루프
    while g_thread.is_alive():
        sleep_sec = stop_retry_interval if target_reached[0] else poll_interval
        time.sleep(sleep_sec)
        if not g_thread.is_alive():
            break

        if not target_reached[0]:
            c_items = get_current_items(cli_path, data_dir=data_dir)
            c_cnt = sum(it.get("Count", 0) for it in c_items if it.get("DisplayName") == monitor_item)
            if c_cnt >= target_total_count:
                print(
                    f"    [{step_label} 목표 도달] {monitor_item}: {c_cnt} >= {target_total_count}. 채집 중단 중...",
                    flush=True,
                )
                target_reached[0] = True

        if target_reached[0] and not stop_confirmed:
            stop_attempts += 1
            s_res = stop_action(cli_path, data_dir=data_dir)
            if isinstance(s_res, dict) and "error" not in s_res:
                print(f"    [*] 채집 중단 확인됨 (시도 {stop_attempts}회).", flush=True)
                stop_confirmed = True
                g_thread.join(timeout=5.0)
                if g_thread.is_alive():
                    stop_confirmed = False
            else:
                err_code = s_res.get("error", "unknown") if isinstance(s_res, dict) else "unknown"
                if stop_attempts < max_stop_retries:
                    print(
                        f"    [!] stop_action 응답({err_code}) - {stop_retry_interval}초 후 재시도 ({stop_attempts}/{max_stop_retries})...",
                        flush=True,
                    )
                else:
                    print(
                        f"    [경고] stop_action 최대 재시도({max_stop_retries}회) 초과. CLI 응답 종료를 대기합니다.",
                        flush=True,
                    )
                    break

    g_thread.join()

    # 인게임 자동 채집 잔여 상태 확인 및 정리
    act = get_activity_status(cli_path, data_dir=data_dir)
    if act and act.get("IsAutoPlaying"):
        print("    인게임 자동 채집 진행 중. 실시간 진행도 모니터링 중...", flush=True)
        auto_stop_attempts = 0
        while True:
            time.sleep(stop_retry_interval if target_reached[0] else poll_interval)
            c_items = get_current_items(cli_path, data_dir=data_dir)
            c_cnt = sum(it.get("Count", 0) for it in c_items if it.get("DisplayName") == monitor_item)

            act = get_activity_status(cli_path, data_dir=data_dir)
            is_auto = act.get("IsAutoPlaying") if act else False

            if not is_auto:
                print(f"    인게임 채집 동작 완료. 현재 수량: {c_cnt}/{target_total_count}", flush=True)
                break

            if c_cnt >= target_total_count or target_reached[0]:
                if not target_reached[0]:
                    print(
                        f"    [{step_label} 목표 도달] {monitor_item}: {c_cnt} >= {target_total_count}. 자동 진행 중단 중...",
                        flush=True,
                    )
                    target_reached[0] = True
                auto_stop_attempts += 1
                s_res = stop_action(cli_path, data_dir=data_dir)
                if isinstance(s_res, dict) and "error" not in s_res:
                    break
                if auto_stop_attempts >= max_stop_retries:
                    print(f"    [경고] 자동 진행 stop_action 최대 재시도({max_stop_retries}회) 초과.", flush=True)
                    break

    post_items = get_current_items(cli_path, data_dir=data_dir)
    post_cnt = sum(it.get("Count", 0) for it in post_items if it.get("DisplayName") == monitor_item)
    gained = post_cnt - start_count
    return gained, post_cnt, gather_res[0], target_reached[0]


def execute_prerequisite_gathering(
    cli_path,
    data_dir,
    target_name,
    prerequisites,
    session_gained,
    prereq_gained,
):
    """
    대체/선행 채집 규칙(data/alternative.md)에 따라 선행 아이템들을 순서대로
    현재 재고 수량과 무관하게 각 1개 이상 채집합니다.

    반환: (success: bool, overweight: bool, error_reason: str | None)
    """
    for idx, prereq in enumerate(prerequisites, start=1):
        print(
            f"    [선행 채집 {idx}/{len(prerequisites)}] 목표 [{target_name}] 유도를 위해 [{prereq}] 1개 이상 채집 시작 (재고 무관)...",
            flush=True,
        )

        # 인벤토리 무게 확인
        inv_w = get_inventory_weight(cli_path, data_dir=data_dir)
        if inv_w:
            cur_w = inv_w.get("CurrentInventoryWeightAsDecimal", 0)
            max_w = inv_w.get("MaxInventoryWeightAsDecimal", 2090)
            print(f"    인벤토리 무게: {cur_w} / {max_w} ({cur_w/max_w*100:.1f}%)")
            if cur_w >= max_w * 0.98:
                print("\n[경고] 인벤토리 무게가 한계(98%)에 도달했습니다. 채집을 안전하게 중단합니다.")
                return False, True, "인벤토리 무게 한계 도달"

        prereq_done = False
        blocked_count = 0

        while not prereq_done:
            curr_items = get_current_items(cli_path, data_dir=data_dir)
            p_start = sum(it.get("Count", 0) for it in curr_items if it.get("DisplayName") == prereq)
            p_target = p_start + 1

            gained, post_cnt, resp, reached = run_gathering_step(
                cli_path=cli_path,
                data_dir=data_dir,
                gather_item=prereq,
                monitor_item=prereq,
                target_total_count=p_target,
                start_count=p_start,
                poll_interval=1.2,
                stop_retry_interval=1.0,
                max_stop_retries=25,
                step_label="선행 채집",
            )

            if gained > 0:
                session_gained[prereq] = session_gained.get(prereq, 0) + gained
                prereq_gained[prereq] = prereq_gained.get(prereq, 0) + gained
                print(
                    f"    [+] 선행 채집 [{prereq}] 완료: +{gained}개 획득 (현재 {post_cnt}개)",
                    flush=True,
                )
                prereq_done = True
                break

            # 획득량 0개인 경우 오류 판정 및 모달 재시도
            if isinstance(resp, dict) and "error" in resp:
                err = resp["error"]
                err_msg = resp.get("message", err)
                if err == "overweight":
                    print(f"\n[오류] 선행 채집 중단: 인벤토리 무게 한도 초과 ({err}).", file=sys.stderr)
                    return False, True, "overweight"
                if err == "blocked":
                    blocked_count += 1
                    if blocked_count > 3:
                        reason = f"선행 채집([{prereq}]) 모달 창 방해 지속 ({err_msg})"
                        print(f"\n[오류] {reason}. [{target_name}] 채집을 건너뜁니다.", file=sys.stderr)
                        return False, False, reason
                    print(
                        f"    [선행 채집] 일시적 모달 방해 발생. 3초 후 재시도 ({blocked_count}/3)...",
                        flush=True,
                    )
                    time.sleep(3)
                    continue
                reason = f"선행 채집([{prereq}]) 실패: {err} ({err_msg})"
                print(f"\n[경고] {reason}. [{target_name}] 채집을 건너뜁니다.", file=sys.stderr)
                return False, False, reason

            reason = f"선행 채집([{prereq}]) 획득량 0개 (진행 불가)"
            print(f"\n[경고] {reason}. [{target_name}] 채집을 건너뜁니다.", file=sys.stderr)
            return False, False, reason

        time.sleep(1.0)

    return True, False, None


def execute_auto_gathering(
    char_name,
    server_name,
    cli_path,
    data_dir,
    target_file,
    single_item=None,
    single_count=None,
    single_gain=None,
    alternative_file=None,
    threshold=10,
    stale_days=3.0,
    max_rounds=0,
    exclude_categories=None,
    exclude_items=None,
    priority_categories=None,
    priority_items=None,
    deprioritize_categories=None,
    deprioritize_items=None,
):
    status = run_cli_cmd(cli_path, "status", data_dir=data_dir)
    if status.get("pipe") != "connected":
        print(f"[오류] CLI 커넥터 연결 상태가 아닙니다: {status}", file=sys.stderr)
        return False

    alt_file_path = alternative_file or os.path.join(data_dir, "alternative.md")
    alt_rules = parse_alternative_rules(alt_file_path)

    print("=" * 70)
    print(f"=== 마비노기 모바일 자동 채집 시스템 시작 ===")
    print(f"* 캐릭터: [{char_name}] (서버: {server_name})")
    print(f"* 타 캐릭터 보류 임계값: {threshold}개 이상")
    print(f"* 타 캐릭터 데이터 만료 기준: {stale_days}일 초과 시 참고용 표기 및 보류 제외")
    if alt_rules:
        print(f"* 대체/선행 채집 규칙 ({len(alt_rules)}건 로드: {os.path.basename(alt_file_path)}):")
        for k, r in alt_rules.items():
            print(f"    - {k} : {r['raw']}")
    if exclude_categories or exclude_items:
        print(f"* 임시 제외 조건: 카테고리={exclude_categories or '없음'}, 아이템={exclude_items or '없음'}")
    if priority_categories or priority_items:
        print(f"* 우선 채집 조건: 카테고리={priority_categories or '없음'}, 아이템={priority_items or '없음'}")
    if deprioritize_categories or deprioritize_items:
        print(f"* 후순위 채집 조건: 카테고리={deprioritize_categories or '없음'}, 아이템={deprioritize_items or '없음'}")
    print("=" * 70)

    # Check custom workflow rules
    has_chat_rule = check_custom_chat_rule(data_dir)
    if has_chat_rule:
        print("[*] 사용자 특수 규칙(workflows_custom.md) 적용: 채집 전 인게임 채팅 안내 활성화")

    # Check gatherable items capabilities
    gatherable = get_gatherable_list(cli_path, data_dir=data_dir)
    gatherable_names = set()
    for g in gatherable:
        if isinstance(g, dict):
            gatherable_names.add(g.get("DisplayName", ""))
        elif isinstance(g, str):
            gatherable_names.add(g)

    if single_item and single_gain is not None and single_gain > 0:
        init_items = get_current_items(cli_path, data_dir=data_dir)
        init_cnt = sum(it.get("Count", 0) for it in init_items if it.get("DisplayName") == single_item)
        ordered_targets = [(single_item, init_cnt + single_gain)]
    elif single_item and single_count:
        ordered_targets = [(single_item, single_count)]
    else:
        raw_targets = parse_targets(target_file)
        ordered_targets = apply_target_filters(
            raw_targets,
            priority_order="bottom-up",
            exclude_categories=exclude_categories,
            exclude_items=exclude_items,
            priority_categories=priority_categories,
            priority_items=priority_items,
            deprioritize_categories=deprioritize_categories,
            deprioritize_items=deprioritize_items,
        )

    other_stocks = load_other_character_stocks(data_dir, char_name, server_name)

    # 타 캐릭터 데이터 신선도 점검
    now = datetime.datetime.now()
    char_stale_info = {}
    for c in other_stocks:
        dt, dt_str = get_character_update_info(data_dir, server_name, c)
        if dt:
            diff_days = (now - dt).total_seconds() / 86400.0
            is_stale = (diff_days > stale_days)
            char_stale_info[c] = {
                "is_stale": is_stale,
                "days": diff_days,
                "date_str": dt_str
            }
        else:
            char_stale_info[c] = {
                "is_stale": True,
                "days": 999.0,
                "date_str": "알 수 없음"
            }

    held_by_others_report = {}
    session_gained = {}
    prereq_gained = {}
    blocked_retries = {}
    skipped_items = {}
    last_prereq_satisfied_for = None
    rounds = 0

    while True:
        if max_rounds > 0 and rounds >= max_rounds:
            print(f"[*] 최대 채집 라운드 수({max_rounds})에 도달하여 종료합니다.")
            break

        # 1. Check current items
        curr_items = get_current_items(cli_path, data_dir=data_dir)
        curr_stock = {}
        for it in curr_items:
            n = it.get("DisplayName")
            curr_stock[n] = curr_stock.get(n, 0) + it.get("Count", 0)

        # 2. Select next target according to priority & filter rules
        next_target = None
        target_info = None

        for name, target_cnt in ordered_targets:
            if name in skipped_items:
                continue

            curr = curr_stock.get(name, 0)
            deficit = target_cnt - curr
            if deficit <= 0:
                continue

            # Check other character stock (단일 수동 품목 지정 시에는 타 캐릭터 보류 미적용, 오래된 데이터는 보류 제외)
            if not single_item:
                held_by_others = False
                for cname, cstock in other_stocks.items():
                    cnt = cstock.get(name, 0)
                    if cnt >= threshold:
                        s_info = char_stale_info.get(cname, {"is_stale": False, "days": 0.0})
                        if s_info["is_stale"]:
                            days_int = int(s_info["days"])
                            print(f"    [참고] 타 캐릭터({cname})에 [{name}] {cnt}개 보유 기록이 있으나 데이터가 오래되어({days_int}일 전) 부족분 계산에서 제외하고 채집 대상에 유지합니다.")
                            held_by_others_report[name] = f"{cname} ({cnt}개 보유) [참고: 오래됨({days_int}일 전)]"
                        else:
                            held_by_others = True
                            held_by_others_report[name] = f"{cname} ({cnt}개 보유)"
                            break
                if held_by_others:
                    continue

            # Check gatherable capability for target and any prerequisite steps
            rule = alt_rules.get(name)
            final_check_item = rule["final_item"] if rule else name
            prereq_check_items = rule["prerequisites"] if rule else []

            if gatherable_names:
                missing_prereqs = [p for p in prereq_check_items if p not in gatherable_names]
                if missing_prereqs:
                    reason = f"선행 채집 아이템({', '.join(missing_prereqs)}) 레벨 부족 또는 채집 도구 미보유"
                    print(f"[경고] [{name}]의 {reason}로 채집할 수 없습니다. 건너뜁니다.")
                    skipped_items[name] = reason
                    continue
                if final_check_item not in gatherable_names:
                    print(f"[경고] [{final_check_item}]은(는) 현재 생활 스킬 레벨 부족 또는 채집 도구 미보유로 채집할 수 없습니다. 건너뜁니다.")
                    skipped_items[name] = "생활 스킬 레벨 부족 또는 채집 도구 미보유"
                    continue

            next_target = name
            target_info = (curr, target_cnt, deficit)
            break

        if not next_target:
            print("\n[+] 모든 목표 아이템이 충족되었거나 타 캐릭터에 보관되어 있어 채집을 완료합니다.")
            break

        curr_cnt, t_cnt, deficit = target_info
        rule = alt_rules.get(next_target)
        prerequisites = rule["prerequisites"] if rule else []
        final_gather_item = rule["final_item"] if rule else next_target

        rounds += 1
        rule_suffix = f" | 규칙: {rule['raw']}" if rule else ""
        print(f"\n>>> [라운드 {rounds}] 채집 목표: [{next_target}] | 현재: {curr_cnt} / 목표: {t_cnt} (부족분: {deficit}개){rule_suffix}")

        # 2-1. Execute prerequisite gathering steps if defined in alternative.md
        if prerequisites and last_prereq_satisfied_for != next_target:
            prereq_ok, prereq_overweight, prereq_err = execute_prerequisite_gathering(
                cli_path=cli_path,
                data_dir=data_dir,
                target_name=next_target,
                prerequisites=prerequisites,
                session_gained=session_gained,
                prereq_gained=prereq_gained,
            )
            if prereq_overweight:
                break
            if not prereq_ok:
                skipped_items[next_target] = prereq_err or "선행 채집 실패"
                last_prereq_satisfied_for = None
                continue
            last_prereq_satisfied_for = next_target

            # 선행 채집 이후 목표 아이템 수량 재확인
            refreshed_items = get_current_items(cli_path, data_dir=data_dir)
            curr_cnt = sum(it.get("Count", 0) for it in refreshed_items if it.get("DisplayName") == next_target)
            deficit = t_cnt - curr_cnt
            if deficit <= 0:
                print(f"    [+] 선행 채집 중 [{next_target}] 목표 수량({t_cnt})이 이미 충족되었습니다.", flush=True)
                last_prereq_satisfied_for = None
                continue

        # 3. Check inventory weight
        inv_w = get_inventory_weight(cli_path, data_dir=data_dir)
        if inv_w:
            cur_w = inv_w.get("CurrentInventoryWeightAsDecimal", 0)
            max_w = inv_w.get("MaxInventoryWeightAsDecimal", 2090)
            print(f"    인벤토리 무게: {cur_w} / {max_w} ({cur_w/max_w*100:.1f}%)")
            if cur_w >= max_w * 0.98:
                print("\n[경고] 인벤토리 무게가 한계(98%)에 도달했습니다. 채집을 안전하게 중단합니다.")
                break

        # 3-1. Apply Custom Chat Rule (workflows_custom.md)
        if has_chat_rule:
            chat_text = f"{next_target} {deficit}개를 채집합니다."
            print(f"    [*] 인게임 채팅 입력: \"{chat_text}\"", flush=True)
            send_chat_message(cli_path, chat_text, data_dir=data_dir)
            time.sleep(2.5)

        # 4~7. Run main gathering step with real-time monitoring and stop_action retry
        gained, post_cnt, resp, reached = run_gathering_step(
            cli_path=cli_path,
            data_dir=data_dir,
            gather_item=final_gather_item,
            monitor_item=next_target,
            target_total_count=t_cnt,
            start_count=curr_cnt,
            poll_interval=2.0,
            stop_retry_interval=1.5,
            max_stop_retries=20,
            step_label="채집",
        )

        if gained > 0:
            session_gained[next_target] = session_gained.get(next_target, 0) + gained
            blocked_retries[next_target] = 0
            print(f"    [+] {next_target} 라운드 완료: +{gained}개 획득 (현재 {post_cnt}/{t_cnt})", flush=True)
        else:
            print(f"    [-] 획득량 없음 (0개). 응답: {resp}", flush=True)

        if post_cnt >= t_cnt:
            last_prereq_satisfied_for = None

        # 8. Check error & retry on modal block only if target was not reached
        if not reached:
            if isinstance(resp, dict) and "error" in resp:
                err = resp["error"]
                err_msg = resp.get("message", err)
                if err == "blocked":
                    blocked_retries[next_target] = blocked_retries.get(next_target, 0) + 1
                    if blocked_retries[next_target] > 3:
                        print(f"\n[오류] 모달 창 방해 지속으로 [{next_target}] 채집을 건너뜁니다.", file=sys.stderr)
                        skipped_items[next_target] = f"모달 창 방해 지속 ({err_msg})"
                        last_prereq_satisfied_for = None
                    else:
                        print(f"    일시적 모달 방해 발생. 3초 후 재시도 ({blocked_retries[next_target]}/3)...", flush=True)
                        time.sleep(3)
                elif err == "overweight":
                    print(f"\n[오류] 채집 중단: 인벤토리 무게 한도 초과 ({err}).", file=sys.stderr)
                    break
                elif err in ["required_consumable_missing", "tool_missing", "tool_broken", "not_enough_currency", "level_too_low"]:
                    print(f"\n[경고] [{next_target}] 채집 불가 ({err}: {err_msg}). 다음 목표로 건너뜁니다.", file=sys.stderr)
                    skipped_items[next_target] = f"{err} ({err_msg})"
                    last_prereq_satisfied_for = None
                else:
                    print(f"\n[경고] [{next_target}] 채집 중 오류 발생 ({err}: {err_msg}). 다음 목표로 건너뜁니다.", file=sys.stderr)
                    skipped_items[next_target] = f"{err} ({err_msg})"
                    last_prereq_satisfied_for = None
            elif gained == 0:
                print(f"\n[경고] [{next_target}] 획득량이 0개이며 추가 진행이 불가하여 다음 목표로 건너뜁니다.", file=sys.stderr)
                skipped_items[next_target] = "획득량 0개 (진행 불가)"
                last_prereq_satisfied_for = None

        time.sleep(1)

    # Final sync
    sync_after_gathering(cli_path, data_dir, char_name, server_name)

    print("\n" + "=" * 50)
    print("=== 채집 세션 최종 결과 보고 ===")
    print("=" * 50)
    print("[1] 이번 세션 신규 채집 내역:")
    for k, v in session_gained.items():
        if k in prereq_gained and prereq_gained[k] == v:
            print(f"  * {k}: +{v}개 채집 완료 (선행 채집)")
        elif k in prereq_gained:
            print(f"  * {k}: +{v}개 채집 완료 (선행 채집 +{prereq_gained[k]}개 포함)")
        else:
            print(f"  * {k}: +{v}개 채집 완료")
    if not session_gained:
        print("  * 신규 채집된 내역이 없습니다.")

    print("\n[2] 타 캐릭터 보유로 채집 보류된 품목 (임계값 10개 이상):")
    for k, v in held_by_others_report.items():
        print(f"  * {k}: {v}")
    if not held_by_others_report:
        print("  * 타 캐릭터 보유로 보류된 품목이 없습니다.")

    print("\n[3] 도구/소모품 부족 등으로 건너뛴 품목:")
    for k, v in skipped_items.items():
        print(f"  * {k}: {v}")
    if not skipped_items:
        print("  * 건너뛴 품목이 없습니다.")
    print("=" * 50)
    return True


def main():
    default_data_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "data"))
    env_file = os.path.join(default_data_dir, "environments.json")

    default_char = "Saki"
    default_server = "던컨"
    default_threshold = 10
    default_stale_days = 3.0

    if os.path.exists(env_file):
        try:
            with open(env_file, "r", encoding="utf-8") as f:
                env_data = json.load(f)
                default_char = env_data.get("inGame", {}).get("activeCharacter", default_char)
                default_server = env_data.get("inGame", {}).get("defaultServer", default_server)
                default_threshold = env_data.get("stockSettings", {}).get("otherCharStockThreshold", default_threshold)
                default_stale_days = float(env_data.get("stockSettings", {}).get("otherCharStaleDays", default_stale_days))
        except Exception:
            pass

    parser = argparse.ArgumentParser(description="마비노기 모바일 자동 채집 실행 스크립트")
    parser.add_argument("--char-name", default=default_char, help=f"현재 채집을 수행할 캐릭터명 (기본값: {default_char})")
    parser.add_argument("--server", default=default_server, help=f"서버명 (기본값: {default_server})")
    parser.add_argument("--cli-path", default=None, help="MabinogiMobile_CLI.exe 경로")
    parser.add_argument("--data-dir", default=default_data_dir, help="data 디렉토리 경로")
    parser.add_argument("--target-file", default=None, help="채집 목표 파일 경로 (기본값: data/target_gathering.md)")
    parser.add_argument("--alternative-file", default=None, help="대체/선행 채집 규칙 파일 경로 (기본값: data/alternative.md)")
    parser.add_argument("--single-item", default=None, help="단일 품목만 채집할 경우 아이템명")
    parser.add_argument("--single-count", type=int, default=None, help="단일 품목 총 목표 수량")
    parser.add_argument("--single-gain", type=int, default=None, help="단일 품목 추가 채집 수량 (현재 재고 + 지정 수량)")
    parser.add_argument("--threshold", type=int, default=default_threshold, help=f"타 캐릭터 보유 보류 임계값 (기본값: {default_threshold})")
    parser.add_argument("--stale-days", type=float, default=default_stale_days, help=f"타 캐릭터 데이터 만료 일수 (기본값: {default_stale_days}일)")
    parser.add_argument("--max-rounds", type=int, default=0, help="최대 채집 라운드 수 (0: 제한 없음)")
    parser.add_argument("--exclude-categories", default="", help="임시 제외할 카테고리 목록 (쉼표 구분, 예: '식재료' 또는 '요리 재료')")
    parser.add_argument("--exclude-items", default="", help="임시 제외할 아이템명 목록 (쉼표 구분)")
    parser.add_argument("--priority-categories", default="", help="우선 채집할 카테고리 목록 (쉼표 구분, 예: '목재' 또는 '목공 재료')")
    parser.add_argument("--priority-items", default="", help="우선 채집할 아이템명 목록 (쉼표 구분)")
    parser.add_argument("--deprioritize-categories", default="", help="가장 후순위로 미룰 카테고리 목록 (쉼표 구분, 예: '식재료' 또는 '요리 재료')")
    parser.add_argument("--deprioritize-items", default="", help="가장 후순위로 미룰 아이템명 목록 (쉼표 구분)")

    args = parser.parse_args()
    data_dir = os.path.abspath(args.data_dir)
    cli_path = resolve_cli_path(args.cli_path, data_dir)
    if args.target_file:
        target_file = args.target_file
    else:
        gathering_target = os.path.join(data_dir, "target_gathering.md")
        target_file = gathering_target if os.path.exists(gathering_target) else os.path.join(data_dir, "target.md")
    alternative_file = args.alternative_file or os.path.join(data_dir, "alternative.md")

    excl_cats = [c.strip() for c in args.exclude_categories.split(",") if c.strip()]
    excl_items = [i.strip() for i in args.exclude_items.split(",") if i.strip()]
    prio_cats = [c.strip() for c in args.priority_categories.split(",") if c.strip()]
    prio_items = [i.strip() for i in args.priority_items.split(",") if i.strip()]
    low_cats = [c.strip() for c in args.deprioritize_categories.split(",") if c.strip()]
    low_items = [i.strip() for i in args.deprioritize_items.split(",") if i.strip()]

    execute_auto_gathering(
        char_name=args.char_name,
        server_name=args.server,
        cli_path=cli_path,
        data_dir=data_dir,
        target_file=target_file,
        single_item=args.single_item,
        single_count=args.single_count,
        single_gain=args.single_gain,
        alternative_file=alternative_file,
        threshold=args.threshold,
        stale_days=args.stale_days,
        max_rounds=args.max_rounds,
        exclude_categories=excl_cats,
        exclude_items=excl_items,
        priority_categories=prio_cats,
        priority_items=prio_items,
        deprioritize_categories=low_cats,
        deprioritize_items=low_items,
    )


if __name__ == "__main__":
    main()
