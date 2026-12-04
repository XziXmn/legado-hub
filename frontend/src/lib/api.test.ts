import { afterEach, describe, expect, it, vi } from "vitest"
import { api, ApiError, apiErrorMessage } from "./api"

describe("subscription API errors", () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it("preserves structured error details", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(
      JSON.stringify({
        detail: {
          code: "subscription_limit_reached",
          message: "已达到当前订阅上限",
          retryable: false,
        },
      }),
      { status: 429, headers: { "Content-Type": "application/json" } },
    )))

    const error = await api.subscribe.myLibrary().catch((caught) => caught)

    expect(error).toBeInstanceOf(ApiError)
    expect(error).toMatchObject({
      status: 429,
      message: "已达到当前订阅上限",
      detail: {
        code: "subscription_limit_reached",
        retryable: false,
      },
    })
  })
})

describe("apiErrorMessage", () => {
  it("prefers the backend structured message", () => {
    expect(apiErrorMessage(new ApiError(403, { message: "仅管理员可执行" }))).toBe("仅管理员可执行")
  })

  it.each([
    [401, "登录状态已失效，请重新登录。"],
    [403, "你没有权限执行此操作。"],
    [404, "请求的资源不存在或已被删除。"],
    [429, "操作过于频繁，请稍后重试。"],
    [503, "服务暂时不可用，请稍后重试。"],
  ])("maps status %s when the backend has no message", (status, expected) => {
    expect(apiErrorMessage(new ApiError(status, {}))).toBe(expected)
  })

  it("uses the supplied fallback for unknown errors", () => {
    expect(apiErrorMessage({}, "自定义失败文案")).toBe("自定义失败文案")
  })
})

it("retries a timed-out TXT chunk at the same offset and uses the confirmed server position", async () => {
  vi.useFakeTimers()
  const file = new File([new Uint8Array(600_000)], "book.txt")
  const progress = vi.fn()
  const fetchMock = vi.fn()
    .mockResolvedValueOnce(Response.json({ receivedBytes: 100_000 }))
    .mockResolvedValueOnce(new Response("Gateway timeout", { status: 524 }))
    .mockResolvedValueOnce(Response.json({ receivedBytes: 362_144 }))
    .mockResolvedValueOnce(Response.json({ receivedBytes: 493_216 }))
    .mockResolvedValueOnce(Response.json({ receivedBytes: 600_000 }))
    .mockResolvedValueOnce(Response.json({ jobId: "finished", status: "queued" }))
  vi.stubGlobal("fetch", fetchMock)
  try {
    const result = api.txtImports.upload("book", file, "", "test-id", progress)
    const check = expect(result).resolves.toMatchObject({ jobId: "finished" })
    await vi.runAllTimersAsync()
    await check
    expect(fetchMock.mock.calls[1][0]).toContain("/chunk?offset=100000")
    expect(fetchMock.mock.calls[1][1].body.size).toBe(262_144)
    expect(fetchMock.mock.calls[2][0]).toContain("/chunk?offset=100000")
    expect(fetchMock.mock.calls[2][1].body.size).toBe(131_072)
    expect(fetchMock.mock.calls[3][0]).toContain("/chunk?offset=362144")
    expect(progress.mock.calls.flat()).toEqual([100_000, 362_144, 493_216, 600_000])
  } finally {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  }
})
