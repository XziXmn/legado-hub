import { useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import {
  AlertTriangle,
  CheckCircle2,
  Loader2,
  RefreshCw,
  RotateCcw,
  ShieldCheck,
} from "lucide-react"
import {
  api,
  apiErrorMessage,
  type CrossPositionRecoveryEligibleItem,
  type CrossPositionRecoveryIneligibleItem,
  type CrossPositionRecoveryPreview,
} from "@/lib/api"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Alert, AlertDescription } from "@/components/ui/alert"
import { ScrollArea } from "@/components/ui/scroll-area"

const RECOVERY_REASON_LABELS: Record<string, string> = {
  target_already_published: "目标章已发布全文",
  manual_supplement: "人工补全保护",
  missing_primary_chapter_identity: "主源章身份缺失",
  synthetic_primary_chapter_identity: "主源章身份为位置合成",
  missing_chapter_task: "缺少章节任务",
  old_position_published: "旧位置已发布",
  neighbor_support_missing: "两侧锚点支持不足",
  snapshot_missing: "缺少本地快照",
  single_source_only: "仅单一来源支持",
  no_cross_source_pair: "缺少跨来源一致",
  no_eligible_candidate: "没有合格候选",
}

function reasonLabel(reason: string) {
  return RECOVERY_REASON_LABELS[reason] || reason
}

function shortHash(value: string) {
  return (value || "").slice(0, 8) || "-"
}

function SummaryTile({ label, value }: { label: string; value: number }) {
  return (
    <div className="rounded-xl border border-slate-200 bg-white p-3">
      <div className="text-xs font-bold text-slate-400 uppercase tracking-wider">{label}</div>
      <div className="mt-1 text-xl font-semibold text-slate-900">{value}</div>
    </div>
  )
}

function EligibleRow({
  item,
  checked,
  disabled,
  onToggle,
}: {
  item: CrossPositionRecoveryEligibleItem
  checked: boolean
  disabled: boolean
  onToggle: () => void
}) {
  const offset = Number(item.offset || 0)
  return (
    <label
      className="flex items-start gap-3 rounded-xl border border-slate-200 bg-white p-3 cursor-pointer"
      data-testid="cross-position-eligible-item"
    >
      <input
        type="checkbox"
        className="mt-1 h-4 w-4 rounded border-slate-300 text-blue-600 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 focus-visible:ring-offset-2"
        checked={checked}
        disabled={disabled}
        onChange={onToggle}
        aria-label={`选择第 ${item.targetIndex} 章 ${item.title}`}
      />
      <div className="min-w-0 flex-1 space-y-1">
        <div className="flex flex-wrap items-baseline gap-x-2">
          <span className="text-sm font-medium text-slate-900">
            第 {item.targetIndex} 章 · {item.title || "未命名章节"}
          </span>
          <span className="text-xs text-slate-500">{item.contentLength} 字</span>
        </div>
        <div className="text-xs text-slate-500">
          来源 {item.selectedSourceId}
          <span className="text-slate-400">
            （旧位置 #{item.selectedOldIndex}，偏移 {offset >= 0 ? "+" : ""}
            {offset}）
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
          <span className="inline-flex items-center text-emerald-600">
            <ShieldCheck className="mr-1 h-3.5 w-3.5" />
            {item.supportingSourceCount} 个来源一致
          </span>
          <span className="font-mono text-[11px] text-slate-500">
            {shortHash(item.beforeHash)} → {shortHash(item.afterHash)}
          </span>
        </div>
      </div>
    </label>
  )
}

function RecoverySelection({
  eligibleItems,
  ineligibleItems,
  busy,
  applyPending,
  rollbackPending,
  refreshing,
  lastBatchId,
  onRefresh,
  onApply,
  onRollback,
}: {
  eligibleItems: CrossPositionRecoveryEligibleItem[]
  ineligibleItems: CrossPositionRecoveryIneligibleItem[]
  busy: boolean
  applyPending: boolean
  rollbackPending: boolean
  refreshing: boolean
  lastBatchId: string
  onRefresh: () => void
  onApply: (payload: {
    targetIndexes: number[]
    expectedHashes: Record<string, string>
  }) => void
  onRollback: () => void
}) {
  // The parent remounts this subtree whenever a fresh preview arrives, so the
  // default "select every eligible row (max 10)" never needs a state effect.
  const [selectedIndexes, setSelectedIndexes] = useState<number[]>(() =>
    eligibleItems.slice(0, 10).map((item) => item.targetIndex),
  )

  const selectedItems = eligibleItems
    .filter((item) => selectedIndexes.includes(item.targetIndex))
    .slice(0, 10)

  const toggleIndex = (targetIndex: number) => {
    setSelectedIndexes((current) =>
      current.includes(targetIndex)
        ? current.filter((value) => value !== targetIndex)
        : [...current, targetIndex].slice(0, 10),
    )
  }

  const handleApply = () => {
    if (!selectedItems.length || busy) return
    const expectedHashes: Record<string, string> = {}
    for (const item of selectedItems) {
      expectedHashes[String(item.targetIndex)] = item.beforeHash
    }
    onApply({
      targetIndexes: selectedItems.map((item) => item.targetIndex),
      expectedHashes,
    })
  }

  return (
    <>
      <ScrollArea className="max-h-[52vh] pr-3">
        <div className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h4 className="text-xs font-bold text-slate-400 uppercase tracking-wider">
              可试写章节
            </h4>
            <div className="flex items-center gap-2">
              <span className="text-xs text-slate-500">
                已选 {selectedItems.length} / 单批最多 10 章
              </span>
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="h-7 text-xs"
                disabled={busy || eligibleItems.length === 0}
                onClick={() =>
                  setSelectedIndexes(
                    eligibleItems.slice(0, 10).map((item) => item.targetIndex),
                  )
                }
              >
                全选
              </Button>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="h-7 text-xs"
                disabled={busy || selectedItems.length === 0}
                onClick={() => setSelectedIndexes([])}
              >
                清空
              </Button>
            </div>
          </div>

          {eligibleItems.length === 0 ? (
            <div className="py-8 text-center text-sm text-slate-400">
              当前没有满足写回条件的历史缺口。
            </div>
          ) : (
            eligibleItems.map((item) => (
              <EligibleRow
                key={`${item.targetIndex}:${item.chapterId}`}
                item={item}
                checked={selectedIndexes.includes(item.targetIndex)}
                disabled={busy}
                onToggle={() => toggleIndex(item.targetIndex)}
              />
            ))
          )}

          {ineligibleItems.length ? (
            <details className="rounded-xl border border-slate-200 bg-white p-3">
              <summary className="cursor-pointer text-sm font-medium text-slate-700">
                暂不可试写（{ineligibleItems.length}）
              </summary>
              <div className="mt-2 space-y-2">
                {ineligibleItems.map((item) => (
                  <div
                    key={`${item.targetIndex}:${item.chapterId || item.title}`}
                    className="text-xs text-slate-500"
                  >
                    <span className="text-slate-700">
                      第 {item.targetIndex} 章 · {item.title || "未命名章节"}
                    </span>
                    <div className="mt-1 flex flex-wrap gap-1">
                      {item.reasons.map((reason) => (
                        <span
                          key={reason}
                          className="rounded bg-slate-100 px-1.5 py-0.5 text-slate-600"
                        >
                          {reasonLabel(reason)}
                        </span>
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            </details>
          ) : null}
        </div>
      </ScrollArea>

      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 pt-3">
        <div className="flex items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={busy || refreshing}
            onClick={onRefresh}
            data-testid="cross-position-refresh"
          >
            {refreshing ? (
              <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />
            ) : (
              <RefreshCw className="mr-1 h-3.5 w-3.5" />
            )}
            刷新预览
          </Button>
          {lastBatchId && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="text-rose-600 hover:bg-rose-50 hover:text-rose-700"
              disabled={busy}
              onClick={onRollback}
              data-testid="cross-position-rollback"
            >
              {rollbackPending ? (
                <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />
              ) : (
                <RotateCcw className="mr-1 h-3.5 w-3.5" />
              )}
              回滚本批
            </Button>
          )}
        </div>
        <Button
          type="button"
          size="sm"
          disabled={busy || selectedItems.length === 0}
          onClick={handleApply}
          data-testid="cross-position-apply"
        >
          {applyPending ? (
            <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />
          ) : null}
          {applyPending ? "试写中…" : `试写所选 ${selectedItems.length} 章`}
        </Button>
      </div>
    </>
  )
}

export function CrossPositionRecoveryDialog({
  bookId,
  open,
  onOpenChange,
  onChanged,
}: {
  bookId: string
  open: boolean
  onOpenChange: (open: boolean) => void
  onChanged: () => void
}) {
  const queryClient = useQueryClient()
  const [lastBatchId, setLastBatchId] = useState("")
  const [notice, setNotice] = useState("")

  const previewQuery = useQuery({
    queryKey: ["library", "book", bookId, "cross-position-recovery"],
    enabled: open,
    staleTime: 0,
    queryFn: async (): Promise<CrossPositionRecoveryPreview> =>
      api.previewCrossPositionRecovery(bookId),
  })

  const preview = previewQuery.data

  const invalidate = () => {
    void queryClient.invalidateQueries({ queryKey: ["library", "book", bookId] })
    onChanged()
  }

  const applyMutation = useMutation({
    mutationFn: (payload: {
      targetIndexes: number[]
      expectedHashes: Record<string, string>
    }) => api.applyCrossPositionRecovery(bookId, payload),
    onSuccess: (resp) => {
      setLastBatchId(resp.batchId || "")
      setNotice(
        `已试写 ${resp.appliedCount} 章` +
          (resp.skippedCount ? `，跳过 ${resp.skippedCount} 章。` : "。"),
      )
      invalidate()
      void previewQuery.refetch()
    },
  })

  const rollbackMutation = useMutation({
    mutationFn: (batchId: string) =>
      api.rollbackCrossPositionRecovery(bookId, { batchId }),
    onSuccess: (resp) => {
      setLastBatchId("")
      setNotice(`已回滚 ${resp.restoredCount} 章，恢复试写前状态。`)
      invalidate()
      void previewQuery.refetch()
    },
  })

  const busy = applyMutation.isPending || rollbackMutation.isPending

  return (
    <Dialog open={open} onOpenChange={(value) => { if (!busy) onOpenChange(value) }}>
      <DialogContent className="max-w-2xl">
        <DialogHeader>
          <DialogTitle>历史复核建议</DialogTitle>
          <DialogDescription>
            只读预览跨位置找回的正文。逐章核对来源、偏移与哈希后，单批最多试写 10 章；写回后可整批回滚。
          </DialogDescription>
        </DialogHeader>

        {previewQuery.isLoading ? (
          <div
            className="py-12 flex flex-col items-center gap-3 text-slate-500 text-sm"
            data-testid="cross-position-loading"
          >
            <Loader2 className="h-6 w-6 animate-spin" />
            正在诊断历史缺口…
          </div>
        ) : previewQuery.isError ? (
          <Alert variant="destructive">
            <AlertTriangle className="h-4 w-4" />
            <AlertDescription>
              {apiErrorMessage(previewQuery.error, "诊断失败，请稍后重试。")}
            </AlertDescription>
          </Alert>
        ) : (
          <>
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
              <SummaryTile label="可试写" value={preview?.summary.eligibleCount ?? 0} />
              <SummaryTile label="维持预览" value={preview?.summary.ineligibleCount ?? 0} />
              <SummaryTile label="单批上限" value={preview?.summary.maxBatchSize ?? 10} />
              <SummaryTile
                label="剩余待分批"
                value={preview?.summary.remainingEligibleCount ?? 0}
              />
            </div>

            {preview?.warnings?.length ? (
              <Alert variant="destructive" data-testid="cross-position-warning">
                <AlertTriangle className="h-4 w-4" />
                <AlertDescription className="space-y-0.5">
                  {preview.warnings.map((warning) => (
                    <div key={warning.code}>· {warning.message}</div>
                  ))}
                </AlertDescription>
              </Alert>
            ) : null}

            {applyMutation.isError && (
              <Alert variant="destructive">
                <AlertTriangle className="h-4 w-4" />
                <AlertDescription>
                  {apiErrorMessage(applyMutation.error, "试写失败，请稍后重试。")}
                </AlertDescription>
              </Alert>
            )}
            {rollbackMutation.isError && (
              <Alert variant="destructive">
                <AlertTriangle className="h-4 w-4" />
                <AlertDescription>
                  {apiErrorMessage(rollbackMutation.error, "回滚失败，请稍后重试。")}
                </AlertDescription>
              </Alert>
            )}
            {notice && (
              <Alert className="border-emerald-200 bg-emerald-50 text-emerald-800">
                <CheckCircle2 className="h-4 w-4" />
                <AlertDescription>{notice}</AlertDescription>
              </Alert>
            )}

            <RecoverySelection
              key={`${previewQuery.dataUpdatedAt}`}
              eligibleItems={preview?.eligibleItems ?? []}
              ineligibleItems={preview?.ineligibleItems ?? []}
              busy={busy}
              applyPending={applyMutation.isPending}
              rollbackPending={rollbackMutation.isPending}
              refreshing={previewQuery.isFetching}
              lastBatchId={lastBatchId}
              onRefresh={() => { void previewQuery.refetch() }}
              onApply={(payload) => applyMutation.mutate(payload)}
              onRollback={() => {
                if (lastBatchId) rollbackMutation.mutate(lastBatchId)
              }}
            />
          </>
        )}
      </DialogContent>
    </Dialog>
  )
}
