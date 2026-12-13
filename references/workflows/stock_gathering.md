# 제2절: 일괄 채집 요청 작업 흐름 (Batch Gathering Stock Replenishment Workflow)

* **갱신 일시**: 2026년 12월 13일

사용자가 `"일괄 채집해줘"` 혹은 `"재고 보충해줘"` 등의 명령을 내렸을 때 수행합니다. **주의**: 본 워크플로우는 특정 단일 아이템만 수동 채집하는 개별 채집 요청을 수행하는 워크플로우가 아니며, `target_gathering.md`의 목표치 대비 현재 계정/캐릭터 부족분을 일괄 파악하여 보충하는 워크플로우입니다. 세부 설정값 및 규칙은 [`references/constants.md`](../constants.md)를 준수합니다.

---

## 1. 워크플로우 다이어그램

```mermaid
flowchart TD
    Start["1. 일괄 채집 요청 수신"] --> CheckConn["2. CLI 연결 확인 (status)"]
    CheckConn --> CheckTarget{"3. 목표치 점검 (target_gathering.md)"}
    CheckTarget -- "목표치 존재" --> CurrentStock["4. 현재 캐릭터 재고 파악 (인벤토리/금고)"]
    CheckTarget -- "목표치 없음/누락" --> SuggestTemplate{"템플릿 목표치(일괄 100개) 권유"}
    SuggestTemplate -- "템플릿 수락" --> ApplyTemplate["템플릿 목표치 적용 (target_gathering.md 생성/갱신)"]
    ApplyTemplate --> CurrentStock
    SuggestTemplate -- "템플릿 거절" --> AskCustomTarget["구체적 목표치 입력 요청"]
    AskCustomTarget --> CurrentStock
    CurrentStock --> CheckOtherChars["5. 타 캐릭터 재고 및 신선도 확인"]
    CheckOtherChars --> DecideGather{"6. 실제 부족 수량 존재 여부<br>(오래된 데이터는 보류 제외)"}
    DecideGather -- "부족 없음 (최신 타캐릭 보유)" --> HoldItem["채집 보류 및 잔여 재고 기록"]
    DecideGather -- "실제 부족분 발생 (미보유/오래됨)" --> PrioritySort["7. 우선순위 결정 (target_gathering.md 아래쪽 우선)"]
    PrioritySort --> CheckToolSkill{"8. 생활 레벨 & 도구/소모품 보유 점검 (get_gatherable_items)"}
    CheckToolSkill -- "레벨 부족 / 도구·소모품 부족" --> NotifyUser["소모품/도구 부족 알림 및 스킵"]
    NotifyUser --> PrioritySort
    CheckToolSkill -- "채집 가능" --> CheckAlt{"9. 대체/선행 채집 규칙 확인<br>(data/alternative.md)"}
    CheckAlt -- "선행 규칙 존재" --> RunPrereq["9-1. 선행 아이템 각 1개 이상 채집<br>(재고 무관, 획득 즉시 stop_action)"]
    RunPrereq --> CheckWeight{"10. 인벤토리 무게 점검 (get_inventory)"}
    CheckAlt -- "규칙 없음" --> CheckWeight
    CheckWeight -- "무게 부족" --> CleanInven["정리 요청 후 작업 중단"]
    CheckWeight -- "무게 여유" --> RunGather["11. execute_gathering 목표 채집 수행 (블로킹 대기)"]
    RunGather --> SyncAfter["12. 채집 후 재고 및 캐릭터 데이터 갱신"]
    HoldItem --> Report["13. 최종 결과 보고 (채집량 + 보류 현황 + 스킵 내역)"]
    SyncAfter --> Report
```

---

## 2. 세부 실행 절차

0. **관리 대상 및 파이썬 스크립트 즉시 실행 원칙**:
   * 재고 관리 대상은 채집(Gathering)을 통해 획득할 수 있는 아이템으로 한정합니다.
   * **(파이썬 스크립트 즉시 실행 & 로직 동기화)**: Python 가상환경(`.venv`)이 갖추어져 있는 경우, 단계별 수동 CLI 호출 대신 표준 스크립트([`scripts/calculate_stock.py`](../../scripts/README.md#3-calculatestockpy-재고-집계-및-부족분-산출) 및 [`scripts/execute_gathering.py`](../../scripts/README.md#4-executegatheringpy-자동-채집-루프-및-실시간-모니터링))를 바로 실행합니다. 워크플로우 문서와 파이썬 스크립트의 로직은 항상 완전한 sync(정합성)를 유지합니다.
1. **작업 시작 및 연결 확인**:
   * `MabinogiMobile_CLI status`로 인게임 연결을 확인합니다.
2. **목표치 점검**:
   * `data/target_gathering.md`를 읽어 관리 대상 채집 아이템의 목표 수량을 확인합니다.
   * `target_gathering.md`가 없거나 특정 아이템의 목표치가 누락된 경우:
     * 사용자에게 템플릿([`references/templates/target_gathering.md`](../templates/target_gathering.md))에 정의된 기본 목표치(`DEFAULT_TARGET_STOCK_QUANTITY`=100개)를 사용할 것을 권유합니다.
     * 사용자가 템플릿을 그대로 사용하겠다고 동의하면 템플릿의 목표치를 적용(`data/target_gathering.md` 생성 또는 갱신)합니다.
     * 사용자가 해당 목표치를 사용하지 않는다고 하면 구체적인 목표 수량을 직접 입력해 줄 것을 요구합니다.
3. **기준 캐릭터 지정 및 재고 파악**:
   * 재고 판단의 기준은 **'현재 접속한 캐릭터'**입니다.
   * 현재 캐릭터의 인벤토리(`_inventory.csv`) 및 개인 금고(`_bank.csv`), 공용 금고(`_bank_all.csv`)를 합산하여 현재 수량을 파악합니다.
4. **타 캐릭터 재고 확인 및 데이터 신선도 점검**:
   * 현재 캐릭터의 재고가 목표치에 미달하는 경우, `data/characters/`에 저장된 다른 캐릭터들의 CSV 데이터를 조회하여 해당 아이템을 보유하고 있는지 확인합니다.
   * **(데이터 신선도 점검)**: 저장된 다른 캐릭터의 상태(`최종 갱신 일시`)가 너무 오래된 경우(기본 3일 초과 등 `OTHER_CHAR_STALE_DAYS` 만료 시), 재고 확인 보고서에는 참고로만 표기하고 채집 시 부족분 계산에는 반영하지 않습니다.
5. **채집 보류 판단 (`OTHER_CHAR_STOCK_THRESHOLD`=10개 기준)**:
   * **최신 상태(유효한)**인 다른 캐릭터에 재고가 **10개 이상** 존재하는 경우에만 해당 아이템의 채집을 보류합니다.
   * **(예외 규칙 1 - 수량 미달)**: 다른 캐릭터가 가진 수량이 **10개 미만**인 경우는 실질적인 재고로 보지 않고 무시하여 채집 대상에 포함합니다.
   * **(예외 규칙 2 - 데이터 만료)**: 다른 캐릭터가 10개 이상 보유하고 있더라도 데이터가 너무 오래된 경우, 재고 확인 시 참고용으로만 표기하고 채집 부족분 계산/보류에는 반영하지 않으며 즉시 채집 대상(부족분)으로 산출합니다.
6. **우선순위 배정 (`TARGET_PRIORITY_RULE`) 및 임시 제외/우선순위 오버라이드**:
   * 기본 우선순위는 `data/target_gathering.md` 목록에서 **아래쪽에 위치한 항목일수록 높은 우선순위**를 가집니다 (`bottom-up`).
   * 사용자가 일회성/임시로 특정 카테고리 또는 아이템의 제외나 우선 진행, 혹은 후순위(가장 낮은 우선순위) 배치를 요청한 경우(예: `"요리 재료 제외하고 목공 재료 우선으로 채집해줘"`, `"요리재료의 우선순위를 제일 낮게 해서 보충해줘"`), 원본 `data/target_gathering.md` 파일을 직접 수정하지 않고 스크립트의 런타임 필터링 및 우선순위 재정렬 인자(`--exclude-categories`, `--exclude-items`, `--priority-categories`, `--priority-items`, `--deprioritize-categories`, `--deprioritize-items`)를 사용하여 처리합니다.
7. **채집 도구 및 생활 스킬 레벨 사전 점검 (`get_gatherable_items`) 및 필수 소모품 점검**:
   * 채집 대상 아이템(및 `data/alternative.md`에 정의된 선행 채집 아이템 포함)에 대해 `get_gatherable_items`를 호출하여, 현재 캐릭터의 생활 스킬 레벨이 충족되는지 및 필요한 채집 도구를 보유/장착하고 있는지 사전에 점검합니다.
   * 레벨이 부족하거나 도구가 없는 경우(`tool_missing`, `tool_broken`), 또는 필수 소모품이 부족한 경우(`required_consumable_missing`, 예: 우유/물이 든 병 채집 시 필요한 빈 병):
     * 해당 품목을 스킵 목록에 기록하고 사용자에게 안내한 뒤, 채집 루프를 중단하지 않고 다음 우선순위 아이템으로 넘어가 채집을 지속합니다.
8. **대체/선행 채집 규칙 적용 (`data/alternative.md`)**:
   * 특정 채집 대상(위치/오브젝트)으로 유도하기 위해 `data/alternative.md`의 규칙 표(`| 목표 아이템 | 채집 순서 | 비고 |`)를 동적으로 읽어와 적용합니다. (예: `상급 통나무 : 라벤더 꽃 -> 상급 통나무`, `양털 : 라벤더 꽃 -> 양털`)
   * 해당 목표 아이템에 선행 채집 항목이 정의되어 있으면, **선행 아이템의 현재 재고 수량 및 타 캐릭터 보유량과 무관하게** 순서대로 각 **1개 이상** 먼저 채집(1개 이상 획득 확인 시 `stop_action` 재시도 포함 즉시 중단)한 뒤 본 목표 아이템 채집을 진행합니다.
   * 동일 목표 아이템의 연속 라운드(예: 100개 단위 추가 채집 또는 일시적 모달 재시도)에서는 불필요한 선행 채집을 중복 실행하지 않으며, 다른 품목으로 전환되거나 새 세션이 시작될 때 다시 선행 채집을 수행합니다.
9. **무게 관리**:
   * 채집 시작 전 `get_inventory`로 인벤토리 잔여 무게를 확인합니다.
   * 무게가 부족하여 채집물을 담을 수 없다면(`overweight` 또는 무게 한도 98% 도달) 작업을 즉시 멈추고 사용자에게 인벤토리 정리를 요청합니다.
10. **채집 수행 (`execute_gathering`)**:
    * 부족한 수량만큼 채집을 실행하며, 목표 수량 도달 시 `stop_action`이 정상 수락될 때까지 재시도하며 안전하게 중단합니다.
    * *(한글 인자 전달 시 UTF-8 Base64 규칙 필수 준수)*
    * 채집이 끝날 때까지 프로세스를 대기(Blocking)합니다.
11. **결과 보고 및 데이터 최신화**:
    * 채집이 완료되면 새로 획득한 수량(선행 채집 획득량 포함), 다른 캐릭터에 보관되어 보류된 재고 현황, 그리고 도구/소모품 부족 등으로 스킵된 품목 현황을 사용자에게 명확히 보고합니다.
    * 채집 후 변동된 인벤토리 정보를 `data/characters/(서버)_(캐릭터)_inventory.csv` 및 `data/characters/(서버)_(캐릭터).md`에 즉시 반영하여 최신 상태를 유지합니다.
