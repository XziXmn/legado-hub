import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { beforeEach, describe, expect, it, vi } from "vitest"
import { api } from "@/lib/api"
import { CrossPositionRecoveryDialog } from "./CrossPositionRecoveryDialog"

// jsdom 不提供 ResizeObserver，Radix ScrollArea 需要它。
class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}
;(window as any).ResizeObserver = (window as any).ResizeObserver || ResizeObserverStub

vi.mock("@/lib/api", () => ({
  apiErrorMessage: (error: any, fallback: string) => error?.message || fallback,
  api: {
    previewCrossPositionRecovery: vi.fn(),
    applyCrossPositionRecovery: vi.fn(),
    rollbackCrossPositionRecovery: vi.fn(),
  },
}))

const beforeHashA = "a".repeat(64)
const afterHashA = "b".repeat(64)
const beforeHashB = "c".repeat(64)
const afterHashB = "d".repeat(64)

const previewPayload = {
  readOnly: true,
  bookId: "book-1",
  window: 10,
  maxBatchSize: 10,
  summary: {
    eligibleCount: 12,
    ineligibleCount: 1,
    remainingEligibleCount: 2,
    maxBatchSize: 10,
    reviewedTargets: 13,
  },
  eligibleItems: [
    {
      targetIndex: 25,
      chapterId: "ch-25",
      title: "第25章 旧位",
      primarySourceChapterId: "official:25",
      officialWordCount: 2100,
      officialPreviewLength: 120,
      beforeHash: beforeHashA,
      afterHash: afterHashA,
      selectedSourceId: "third_a",
      selectedSourceBookId: "third_a:book",
      selectedSourceChapterId: "third_a:ch-30",
      selectedOldIndex: 30,
      offset: 5,
      supportingSources: [{ sourceId: "third_b", sourceName: "第三方乙" }],
      supportingSourceCount: 2,
      contentLength: 2080,
    },
    {
      targetIndex: 31,
      chapterId: "ch-31",
      title: "第31章 旧位",
      primarySourceChapterId: "official:31",
      officialWordCount: 1900,
      officialPreviewLength: 100,
      beforeHash: beforeHashB,
      afterHash: afterHashB,
      selectedSourceId: "third_a",
      selectedSourceBookId: "third_a:book",
      selectedSourceChapterId: "third_a:ch-27",
      selectedOldIndex: 27,
      offset: -4,
      supportingSources: [{ sourceId: "third_b", sourceName: "第三方乙" }],
      supportingSourceCount: 2,
      contentLength: 1880,
    },
  ],
  ineligibleItems: [
    {
      targetIndex: 20,
      title: "第20章 无锚点",
      chapterId: "ch-20",
      reasons: ["neighbor_support_missing"],
    },
  ],
  warnings: [
    {
      code: "batch_truncated",
      message: "另有 2 个合格目标未进入本批，请分批试写",
    },
  ],
}

function renderDialog(props: Partial<Parameters<typeof CrossPositionRecoveryDialog>[0]> = {}) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const onChanged = vi.fn()
  const onOpenChange = vi.fn()
  const view = render(
    <QueryClientProvider client={queryClient}>
      <CrossPositionRecoveryDialog
        bookId="book-1"
        open={true}
        onOpenChange={onOpenChange}
        onChanged={onChanged}
        {...props}
      />
    </QueryClientProvider>,
  )
  return { ...view, onChanged, onOpenChange }
}

describe("CrossPositionRecoveryDialog", () => {
  beforeEach(() => {
    vi.clearAllMocks()
    ;(api.previewCrossPositionRecovery as any).mockResolvedValue(previewPayload)
    ;(api.applyCrossPositionRecovery as any).mockResolvedValue({
      batchId: "batch-1",
      bookId: "book-1",
      appliedCount: 1,
      skippedCount: 0,
      applied: [],
      skipped: [],
      summary: previewPayload.summary,
    })
    ;(api.rollbackCrossPositionRecovery as any).mockResolvedValue({
      batchId: "batch-1",
      bookId: "book-1",
      restoredCount: 1,
      alreadyRolledBack: false,
    })
  })

  it("renders the read-only preview with warnings, support, offsets and hashes", async () => {
    renderDialog()

    expect(screen.getByTestId("cross-position-loading")).toBeInTheDocument()
    await waitFor(() => {
      expect(screen.getAllByTestId("cross-position-eligible-item")).toHaveLength(2)
    })
    expect(api.previewCrossPositionRecovery).toHaveBeenCalledWith("book-1")

    const tile = screen.getByText("可试写").parentElement as HTMLElement
    expect(within(tile).getByText("12")).toBeInTheDocument()
    expect(screen.getByText("维持预览")).toBeInTheDocument()
    expect(screen.getByText("单批上限")).toBeInTheDocument()
    expect(screen.getByText("剩余待分批")).toBeInTheDocument()

    const warning = screen.getByTestId("cross-position-warning")
    expect(warning).toHaveTextContent("另有 2 个合格目标未进入本批")

    const items = screen.getAllByTestId("cross-position-eligible-item")
    expect(items[0]).toHaveTextContent("第 25 章")
    expect(items[0]).toHaveTextContent("2 个来源一致")
    expect(items[0]).toHaveTextContent("旧位置 #30，偏移 +5")
    expect(items[0]).toHaveTextContent("aaaaaaaa → bbbbbbbb")
    expect(items[1]).toHaveTextContent("旧位置 #27，偏移 -4")
    expect(items[1]).toHaveTextContent("cccccccc → dddddddd")

    expect(screen.getByText(/暂不可试写（1）/)).toBeInTheDocument()
    expect(screen.getByText("两侧锚点支持不足")).toBeInTheDocument()
    expect(screen.getByText("已选 2 / 单批最多 10 章")).toBeInTheDocument()
  })

  it("applies selected chapters with their expected hashes and offers rollback", async () => {
    const user = userEvent.setup()
    const { onChanged } = renderDialog()

    await waitFor(() => {
      expect(screen.getAllByTestId("cross-position-eligible-item")).toHaveLength(2)
    })
    await user.click(screen.getByLabelText("选择第 31 章 第31章 旧位"))
    await user.click(screen.getByTestId("cross-position-apply"))

    await waitFor(() => {
      expect(api.applyCrossPositionRecovery).toHaveBeenCalledWith("book-1", {
        targetIndexes: [25],
        expectedHashes: { "25": beforeHashA },
      })
    })
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1))
    await waitFor(() => {
      expect(screen.getByTestId("cross-position-rollback")).toBeInTheDocument()
    })
    expect(screen.getByText(/已试写 1 章/)).toBeInTheDocument()
  })

  it("rolls back the last batch and hides the rollback action", async () => {
    const user = userEvent.setup()
    const { onChanged } = renderDialog()

    await waitFor(() => {
      expect(screen.getAllByTestId("cross-position-eligible-item")).toHaveLength(2)
    })
    await user.click(screen.getByTestId("cross-position-apply"))
    await waitFor(() => {
      expect(screen.getByTestId("cross-position-rollback")).toBeInTheDocument()
    })
    await user.click(screen.getByTestId("cross-position-rollback"))

    await waitFor(() => {
      expect(api.rollbackCrossPositionRecovery).toHaveBeenCalledWith("book-1", {
        batchId: "batch-1",
      })
    })
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(2))
    await waitFor(() => {
      expect(screen.queryByTestId("cross-position-rollback")).not.toBeInTheDocument()
    })
    expect(screen.getByText(/已回滚 1 章/)).toBeInTheDocument()
  })
})
