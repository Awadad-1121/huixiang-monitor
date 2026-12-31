#!/bin/bash
# 持续监控循环：每 INTERVAL 秒检查一次，共 ROUNDS 轮
# 设计意图：单次 GitHub Actions 运行覆盖数小时，靠轮次而不是靠 schedule 频率保证 3 分钟粒度
set -u

ROUNDS="${ROUNDS:-300}"
INTERVAL="${INTERVAL:-60}"
COUNT_FILE=".new_count"
BRANCH="main"

START_TS=$(date +%s)
echo "持续监控启动：共 ${ROUNDS} 轮，每轮间隔 ${INTERVAL} 秒（约 $((ROUNDS * INTERVAL / 60)) 分钟）"

# 确保处于可推送的分支状态
git checkout -B "$BRANCH" "origin/$BRANCH" >/dev/null 2>&1 || echo "分支切换跳过"

commit_and_push() {
    local n="$1"
    [ -z "$n" ] && return 0
    [ "$n" = "0" ] && return 0

    # 清掉可能残留的 rebase 状态
    if [ -d .git/rebase-merge ] || [ -d .git/rebase-apply ]; then
        git rebase --abort >/dev/null 2>&1 || true
    fi

    git add monitor_state.json
    [ -f "notified_ids.txt" ] && git add notified_ids.txt
    if git diff --cached --quiet; then
        echo "状态文件无变化，跳过提交"
        return 0
    fi

    git config user.name "questionnaire-monitor-bot"
    git config user.email "actions@users.noreply.github.com"
    git commit -m "chore: 更新问卷状态（新增 ${n} 条） $(date -u '+%Y-%m-%d %H:%M UTC')" || true

    # 不用 --autostash：改动已提交，避免 autostash 把状态文件改动丢失或冲回旧版本
    git fetch -q "origin/$BRANCH" >/dev/null 2>&1 || true
    git rebase "origin/$BRANCH" >/dev/null 2>&1 || {
        if [ -d .git/rebase-merge ] || [ -d .git/rebase-apply ]; then
            git rebase --abort >/dev/null 2>&1 || true
        fi
        echo "拉取冲突，已回退 rebase"
    }

    if git push origin "HEAD:$BRANCH" >/dev/null 2>&1; then
        echo "状态已推送"
    else
        echo "推送失败，保留本地提交等待下一轮"
    fi
}

for i in $(seq 1 "$ROUNDS"); do
    ELAPSED=$(( $(date +%s) - START_TS ))
    echo ""
    echo "===== 第 ${i}/${ROUNDS} 轮 | 已运行 ${ELAPSED}s | $(date -u '+%Y-%m-%d %H:%M:%S UTC') ====="

    # 每轮先对齐远端 main 的状态与台账：段启动快照可能落后于 main 最新提交，
    # 不同步会把前一段最后几分钟已通知过的问卷当新增重发
    python3 sync_state.py --branch "$BRANCH" || echo "状态同步异常，继续本轮"

    rm -f "$COUNT_FILE"
    if python3 huixiang_monitor.py --log monitor.log --count-out "$COUNT_FILE"; then
        N=$(cat "$COUNT_FILE" 2>/dev/null || echo 0)
    else
        echo "本轮执行异常，继续下一轮"
        N=0
    fi
    [ -z "$N" ] && N=0
    echo "本轮新增：${N} 条"
    tail -n 3 monitor.log 2>/dev/null || true

    commit_and_push "$N"

    if [ "$i" -lt "$ROUNDS" ]; then
        sleep "$INTERVAL"
    fi
done

echo ""
echo "===== 循环结束，共完成 ${ROUNDS} 轮，耗时 $(( $(date +%s) - START_TS ))s ====="
