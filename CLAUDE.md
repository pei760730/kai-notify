# CLAUDE.md — kai-notify

> 接手先讀。kai-notify = 後端唯一「對外通知出口器官」:任何 repo 一行
> (`uses: pei760730/kai-notify@v1`,或 in-process `from kai_notify import notify`)
> 把一則訊息推到 owner 的 Telegram(@MYNOOTIFYBot)。**它現在是 ~12 個 repo 的共用
> 相依,改壞它 = 整個後端同時失聲(而且因為 fail-soft,是靜默失聲)。**

## 載重不變式(改任何一條前先證明沒破;破了就回退)

- **fail-soft**:token 缺 / Telegram 掛 → log + 回 False,**永不 raise**。通知掛掉
  不能反過來弄死呼叫端 cron。這是本 repo 的地基,不為任何功能讓步。
- **fail-closed**:只推 env 設定的單一 chat id;token / chat id 只從 env/secret 讀,
  **永不硬寫進 code**(repo 是 PUBLIC)。
- **純文字**:不用 MarkdownV2(escaping 會靜默掉訊)。
- **stdlib-only 核心**:`python/kai_notify/` 零依賴才能被 vendored;action 直接 import
  它 = 單一真相源,**不得複製第二份實作**(TS 版已因此砍除)。
- **長度按 UTF-16 截斷**:Telegram 的 4096 是 UTF-16 單位、emoji 佔 2;按 code point
  算會漏截,超長訊息被 400 後又被 fail-soft 靜默吞掉。

## 消費端契約(改這些 = 同時改 ~12 個 repo,先數清楚再動)

- secret:`KAI_NOTIFY_BOT_TOKEN` + `KAI_NOTIFY_CHAT_ID`(每 repo 各設一份;個人帳號
  的 secret 不能跨 repo 共用)。
- action inputs:`text` | `title`+`items` | `label`+`value`(+`floor`+`unit`,green-but-empty
  告警) | `bot-token`/`chat-id`(覆蓋 env)。**改 input 名 = 破契約、12 repo 靜默失聲。**
  input 集合由 `test_action_contract.py` 釘死(含 inputs→KN_* 膠水),改動要同步更新。
- 消費端 pin **`@v1`**(移動式 major tag),不是 `@main`;放版要
  `git tag -f v1 && git push -f origin v1` —— main 動不等於 fleet 動。

## Decisions

- **砍 TS 平行實作**(e2ed2d8):零 import、雙核維護是純負債。Node 消費端走 action。
- **fleet-digest = 看門狗的看門狗**(PR #1/#7):action fail-soft ⇒ 壞掉是靜默的;
  每天 07:00 輪詢 16 條 cron 狀態(2026-07-11 補 gdrive 月審 + th-customs 月掃)、一天一則(全綠一行 / 只列出事的),history 存
  `state/fleet_history.json`(git 當 store,不引新平台)。⚠ **殘留盲點**:它用同一隻
  bot 發,bot 死了它也發不出「我死了」;目前靠「訊息沒來 = 管線死」的缺席訊號
  mitigate,刻意不加 out-of-band 通道(避免過度工程)。
- **cancelled 算失敗 + 補監控名單**(2026-07-26,帶具體事件重開封版):
  (a) `_assess` 原本把 `cancelled` 併進「沒事」,但 job 層 `timeout-minutes` 逾時被殺
  的 conclusion 就是 cancelled 而非 failure —— 卡到逾時對 owner 等於「這輪沒做完」。
  (b) 名單原本只有 `media-sorter/ytdlp-weekly-check.yml`,沒有真正的下載佇列
  `collector.yml`;該管線 2026-07-02～07-26 因 OAuth 失效靜默死 24 天,而 digest 全綠 ——
  看門狗沒瞎,是沒被指派去看那裡。同批補上 `last30days/daily-brief.yml`。
  兩者都有迴歸測試釘住。**這是本檔「出現真實事件才重開」條款的一次正當觸發**,
  不是「讓它更好」的泛想。⚠ 未動 fail-soft、未改 action inputs、未加 out-of-band 通道
  (後者仍維持刻意不做的決定)。
- **digest 看得見 workflow 的開關狀態**(2026-08-02,帶具體事件重開封版):
  `_assess` 原本只看「最近一次 run 的結論」,看不到 workflow 本身是 active 還是
  disabled。**停用的 workflow 不會再產生新 run**,所以它最後一次 run 的結論被永遠
  凍結 —— 2026-08-01 owner 裁示停掉 `th-customs-scan/scan.yml`(MOC open-data API
  對外關閉,每月只是燒 runner 到逾時),那條的最後一次 run 是 07-25 的 `cancelled`,
  於是 digest 從此每天回報「❌ th-customs 月掃 — 被中止(連 N 天)」,天數還一直長。
  它沒有壞,是被關掉了。實測(對真 fleet dry-run):修前「有 2 個要你看一下」,
  修後「有 1 個」+ 一行 🔕。
  - `disabled_manually` → kind `off`:不計入「要你看一下」,但**每天照列一行**,
    絕不消失(honesty 不變式:可以不喊狼,不可以假裝那條 cron 不存在)。
  - `disabled_inactivity` → 仍算 `fail` 且措辭不同:GitHub 對「repo 60 天沒動靜」
    的排程會自動關掉**且不通知任何人**,那是真的靜默死亡。兩者共用同一 code path、
    只差 state 字串,已用一對正反測試釘死,擋「乾脆把所有 disabled_* 都靜音」。
  - ⚠ 未動 fail-soft(`_workflow_states` 讀不到就回 `{}`,判讀原樣退回)、未改 action
    inputs、未加 out-of-band 通道。
  - ⚠ **這不是降噪功能**。本檔 Lessons 明令「想在 digest 加降噪 / 分級先問痛不痛」,
    其失效條件(訊量暴增到洗版)並未成立 —— 本次改的是**判讀正確性**:把「被關掉」
    講成「壞掉」是錯的判讀,不是吵。原本考慮做的「已知問題暫緩清單」已據該條否決。
- **notify_metric**(PR #8):跑成功但產出 0(green-but-empty)是內容管線的真失敗。
- **補 fitbit freshness 進監控名單**(2026-09-02,帶具體事件重開封版):fitbit 健康金庫
  的雲端看門狗紅了只停在 Actions 頁(09-01 紅兩次、owner 零則);該 repo 刻意不放通知
  secret,由名單讀 run 結論補最後一哩。只加一筆 + 迴歸釘子;未動 fail-soft、未改 action
  inputs、未加 out-of-band 通道。

- **補 AV health 進監控名單**(2026-09-03,帶具體事件重開封版):AV 的四層憲法迴圈只在
  對話開著時轉,臉表 artifact 陳舊三個月、離過期 6 天沒人知道;新裝的週一感測器
  `health.yml` 紅了會只停在 Actions 頁。該 repo 只有 NOTION_API_TOKEN、刻意不放通知
  secret,由名單讀 run 結論補最後一哩。只加一筆 + 迴歸釘子;未動 fail-soft、未改 action
  inputs、未加 out-of-band 通道。

- **名單腐爛的兩種型態,改成機器判**(2026-09-07,帶具體事件重開封版):
  **事件**:committed `state/fleet_history.json` 顯示 `media-sorter/collector.yml` 與
  `ytdlp-weekly-check.yml` 兩條 **7/7 天 stale**、`_fleet` **7/7 天 problem** ——
  而那兩支 workflow 早已從 media-sorter 刪除(下載改走 GAS webhook relay,最後一次
  collector run 是 08-29)。digest 把「這個檔案不存在」報成「該跑沒跑」,
  「後端一切正常」整整 13 天不可能出現。同期 `ig-insights-sync` 被 archived,
  GitHub 停止派送排程卻**不改 workflow 的 state**(token-refresh.yml 實測仍是
  `active`),它的 8 天 weekly 門檻在 09-07T06:06Z 越線 —— 當天 digest 00:49 跑、
  差 6 小時擦身而過,隔天就會變成第三條永久假警報。
  - `_repo_archived()` + `_assess(archived=)`:archived → kind `off`,措辭直接說
    「請把它從 MONITORED 移掉」。archived 先於 state 與 run 判讀。
  - `_workflow_states()` **回傳 `dict | None`**(原本讀不到回 `{}`):這份清單同時
    是「這支還在不在 repo 裡」的唯一依據,`{}` 會讓一次網路失敗把每條監控都判成
    檔案不見了。`exists=None`(沒讀到)與 `exists=False`(讀到了、沒有它)是相反的
    兩件事,已用一對正反測試釘死 —— **看門狗把自己的失明報成全世界的死亡,比不報還糟**。
  - 名單同步收斂 20 → 17 筆:刪 media-sorter 兩筆死靶與 ig-insights-sync 兩筆;
    media-sorter 的哨兵**換靶不撤哨**,改指向活的 `backlog-watch.yml`(2026-07-26
    那個 24 天靜默死的教訓沒有過期,所以測試是改指不是刪除)。
  - 實測(對真 fleet dry-run,不發訊、不動 history):修後「有 **1** 個要你看一下」,
    且那 1 個是當天第一次出現的真訊號;🔕 th-customs 月掃照列,其他 15 個正常。
  - ⚠ 未動 fail-soft、未改 action inputs、未加 out-of-band 通道。

- **自然排程與補跑不混算（2026-11-20，Digest O）**：GitHub 最新 run 可以是不同事件或分支；Collector 的 heartbeat 補觸發是 `workflow_dispatch`，也可能正常執行，但不能證明自然排程有準時。摘要依 repo 目前預設分支的 `schedule` 首輪和原有門檻記健康史；同 run ID 的重跑不覆蓋其首輪，有重跑才查 attempt 1，無從確認則保留 unknown。較晚且仍新鮮的預設分支補跑可附註，不改自然排程結論。所有附加讀取在原 scan budget 內、不可擠掉各條主查詢；沒有比較後續產出、通知或工作內容。只有自然 digest 的首輪占當天 Taipei 歷史格，手動執行或按重跑都不占。尚未完結是 pending，不算健康或故障；下個確認成功仍會回看 pending 前的失敗。workflow 清單只有確認完整才能證明刪除；不翻頁，保留看到的開關、缺席照查自然 run。既有 Actions 的共用 cancel-in-progress 仍可能讓手動執行取消自然 digest；此修只保護歷史寫入，不改排程互斥。未新增欄位、排程、憑證或通知通道。

- **失敗後用個人帳號重跑成功 → 照列、不叫人(2026-12-23,帶具體事件重開封版)**:gdrive 雙月審
  11-01 自然排程失敗、11-29 Owner 手動重跑成功,digest 卻每天算成「要你看一下」,
  而且要喊到 01-01 下次雙月排程。Owner 同意手動重跑成功也算恢復。
  - **沒有推翻上一條(Digest O)**:kind 與歷史仍記自然排程的 `fail`,`_fleet` 仍記
    `problem`(不會灌進連續全綠);只改「要不要計入要你看一下」,改列 🔧 一行。
  - 只認 `triggering_actor.type == "User"`:collector heartbeat 的補觸發是 Bot,認它
    會讓反覆失敗的排程自動被蓋掉。AI 用 Owner 帳號重跑也是 `User`,算數。讀不到是誰也不算。
  - 手動觸發必須在失敗**結束之後**才開始(比 `updated_at`,Codex 審 #55 抓到):兩次重疊時,
    先成功的那次證明不了後來的失敗已修好。先後無法確認就照舊叫人。
  - 手動觸發只有 `_DISPATCH_EQUALS_SCHEDULE` 裡的四條低頻排程算數(獨立審查抓到):有些 workflow
    手動跑可選試跑、或少跑只在 schedule 才有的 job,成功不代表補好。加進名單前先讀 yml,確認沒有
    inputs、沒有 schedule 限定的 job;那邊之後加了 inputs 要回來移除。對同一次執行按重跑則一律算。
  - stale / unknown / 已超過應到判斷窗的失敗都不適用:重跑證明不了排程會來。
    失敗之後的手動觸發或重跑只要有一筆沒成功,或根本查不到有沒有,也照舊叫人。唯一例外
    (2026-12-24):沒成功的手動觸發在「對原本那次按重跑且成功」開始之前就已結束(比它的
    `updated_at` 與重跑的 `run_started_at`),且兩者 `head_sha` 相同,算是先試沒成、後來修好,
    不再叫人。重跑用的是原本的 commit、手動觸發用最新的,所以 commit 不同時舊版成功證明
    不了新版沒壞(獨立審查 #56 抓到)。commit 不同、重疊、重跑之後才失敗、任一項讀不到,都照舊叫人。
  - 同批:寫歷史時移除已不在 MONITORED 的條目(實例:media-sorter 兩支 9 月就移出
    名單,舊的 7 格 stale 仍留在檔裡,12-23 被誤讀成「現在每天在報」)。
  - ⚠ 未動 fail-soft、未改 action inputs、未加 out-of-band 通道。

## Lessons(觸發 → 教訓;理由 / 證據 / 失效條件)

- **觸發:準備在本 repo 動手 → 先 `git fetch origin` + `gh pr list`,確認沒有第二條
  活動線再改;發現有,先停手請 owner 關一邊。**
  - 理由:這是 ~12 repo 的共用 hub,又常有多個 agent session 同時進來,並行改必撞。
  - 證據:2026-07-03 五 PR 三線撞車(global memory);同日本 session push 被 reject 需 rebase。
  - 失效:若改為單一維護者 / 單線流程,可放寬。
- **觸發:想在 `_send` / digest 加「更聰明」的東西(降噪 / 分級 / 去重 / 自我健檢)
  → 先問這 fleet 是否真的痛,再問能不能用測試或規則擋,最後才寫 code。**
  - 理由:更智能 ≠ 更多;每個訊號要自己掙到位置,否則衰退成噪音(警告必配修復)。
  - 證據:預設仍是「只在出事時說話」;fleet 已 ~12 消費端(門檻已過)才做的 digest。
  - 失效:訊量暴增到洗版時,再回來做降噪。
- **觸發:又想對本 repo 開一輪「深挖 / 讓它更好 / 更自我進化」→ 先問「自上次審查後有無
  真實事件或新證據」;沒有就回 [維持現狀 / 封版],不再開審。本 hub 已封版收斂。**
  - 理由:核心不變式齊、契約有測試守(#9 + glue)、治理在(本檔)、fleet-digest 自監控且
    idempotency 已驗。對穩定 hub 反覆深挖 = 燒 Actions 額度 + 加表面 + 撞車風險,報酬遞減
    (協議:複雜度/規則成長本身是警訊,不是成果)。
  - 證據:2026-07-05~06 一週內三輪深度審(兩次多代理 deep-dig + 一次 Fable-5),第三輪
    fleet_history 全綠、velocity 只剩每日 heartbeat chore、零活 bug —— 已無根因級問題可挖。
  - 失效:出現真實事件(某 cron 靜默死 / 契約被破 / Telegram 或 token 故障 / 新增一類消費端)
    才重開,且帶那個具體事件進來,不是「讓它更好」的泛想。
