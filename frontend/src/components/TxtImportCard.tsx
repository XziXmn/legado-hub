import { useEffect, useRef, useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { Upload, Loader2 } from "lucide-react"
import { api, ApiError, apiErrorMessage, newTxtUploadId } from "@/lib/api"
import { Card, CardHeader, CardTitle, CardContent } from "@/components/ui/card"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription } from "@/components/ui/dialog"

const active = new Set(["receiving", "queued", "parsing", "matching", "publishing", "waiting", "rolling_back"])
const labels: Record<string, string> = { receiving: "上传中", queued: "等待处理", parsing: "拆分章节", matching: "匹配官方预览", publishing: "应用正文和热评", waiting: "等待书籍处理完成", rolling_back: "回退中", completed: "全部应用", partial: "部分应用", failed: "导入失败", cancelled: "已取消", rolled_back: "已回退" }

export function TxtImportCard({ bookId, disabled = false }: { bookId: string; disabled?: boolean }) {
  const client = useQueryClient()
  const [open, setOpen] = useState(false)
  const [file, setFile] = useState<File | null>(null)
  const [encoding, setEncoding] = useState("")
  const [confirmed, setConfirmed] = useState(false)
  const [message, setMessage] = useState("")
  const [uploadId, setUploadId] = useState("")
  const [receivedBytes, setReceivedBytes] = useState(0)
  const [selectedJob, setSelectedJob] = useState("")
  const lastVersion = useRef("")
  const eligibility = useQuery({
    queryKey: ["txt-import", bookId, "eligibility"],
    queryFn: () => api.txtImports.eligibility(bookId),
    enabled: Boolean(bookId && api.txtImports),
    refetchInterval: 5000,
    retry: false,
  })
  const jobId = selectedJob || eligibility.data?.latestJobId || ""
  const job = useQuery({
    queryKey: ["txt-import", bookId, jobId],
    queryFn: () => api.txtImports.job(bookId, jobId),
    enabled: Boolean(jobId),
    refetchInterval: (query) => active.has(query.state.data?.status || "") ? 2000 : false,
    retry: false,
  })
  const status = job.data?.status || ""
  const count = job.data?.report.appliedChapters || 0
  useEffect(() => {
    const version = `${jobId}:${status}:${count}`
    if (!jobId || version === lastVersion.current) return
    lastVersion.current = version
    void client.invalidateQueries({ queryKey: ["library", "book", bookId] })
    void client.invalidateQueries({ queryKey: ["reading"] })
    void client.invalidateQueries({ queryKey: ["library", "chapter-body"] })
    void client.invalidateQueries({ queryKey: ["library"] })
    void client.invalidateQueries({ queryKey: ["txt-import", bookId, "eligibility"] })
  }, [bookId, jobId, status, count, client])
  const upload = useMutation({
    mutationFn: (id: string) => api.txtImports.upload(bookId, file!, encoding, id, setReceivedBytes),
    onSuccess: (result) => {
      setSelectedJob(result.jobId)
      client.setQueryData(["txt-import", bookId, result.jobId], result)
      setOpen(false); setFile(null); setConfirmed(false); setMessage("")
      setUploadId(""); setReceivedBytes(0)
      void eligibility.refetch()
    },
    onError: (error) => { setMessage(apiErrorMessage(error)); void eligibility.refetch() },
  })
  const action = useMutation({
    mutationFn: async ({ id, value }: { id: string; value: "cancel" | "rollback" }) => {
      try {
        await api.txtImports.action(bookId, id, value)
      } catch (error) {
        if (value !== "cancel" || id !== uploadId || !(error instanceof ApiError) || error.status !== 404) throw error
      }
    },
    onSuccess: (_, { id, value }) => {
      if (value === "cancel" && id === uploadId) {
        setUploadId(""); setReceivedBytes(0); setFile(null); setConfirmed(false); setOpen(false)
      }
      setMessage(""); void job.refetch(); void eligibility.refetch()
    },
    onError: (error) => setMessage(apiErrorMessage(error)),
  })
  const uploadEnded = Boolean(uploadId && !upload.isPending && jobId === uploadId && ["failed", "cancelled"].includes(status))
  const canResume = Boolean(uploadId && !uploadEnded && eligibility.data?.enabled && !disabled && !upload.isPending)
  function resetFailedUpload() {
    setUploadId(""); setReceivedBytes(0); setMessage("")
  }
  if (!eligibility.data?.enabled && !jobId) return null
  const canUpload = Boolean(eligibility.data?.canUpload && !disabled && !upload.isPending)
  return <Card>
    <CardHeader><CardTitle className="text-base">整本 TXT 与热评匹配 <span className="text-xs text-amber-700">实验功能</span></CardTitle></CardHeader>
    <CardContent className="space-y-3 text-sm">
      <p className="text-slate-600">上传整本书的 TXT，按当前官方目录逐章与官方正文或预览对齐。通过的正文和可定位热评将对所有订阅者生效。</p>
      <div className="flex flex-wrap items-center gap-3">
        <Button disabled={!canUpload && !canResume} onClick={() => { setOpen(true); setMessage(""); if (uploadEnded) resetFailedUpload() }}><Upload className="mr-2 h-4 w-4" />{canResume ? "继续上传" : "上传整本 TXT"}</Button>
        {!canUpload && <span className="text-slate-500">{disabled ? "请等待当前操作完成" : eligibility.data?.reasonMessage || "正在检查上传条件"}</span>}
      </div>
      {!!eligibility.data?.history?.length && <label className="block">导入记录<select aria-label="导入记录" className="ml-3 rounded border p-1" value={jobId} onChange={(event) => setSelectedJob(event.target.value)}>{eligibility.data.history.map((item) => <option key={item.job_id} value={item.job_id}>{item.job_id.slice(0, 8)} · {labels[item.status] || item.status}</option>)}</select></label>}
      {job.data && <div className="space-y-2 rounded-md bg-slate-50 p-3" aria-live="polite">
        <div className="flex items-center gap-2">{active.has(status) && <Loader2 className="h-4 w-4 animate-spin" />}{labels[status] || status}{job.data.cancelRequested && "（正在停止）"}</div>
        <p>TXT {job.data.report.txtChapters || 0} 章 / 官方 {job.data.report.officialChapters || 0} 章；已应用 {count} 章，跳过 {job.data.report.skippedChapters || 0} 章</p>
        <p>获取热评锚点 {job.data.report.hotAnchors || 0}，定位成功 {job.data.report.matchedAnchors || 0}。热评仅覆盖接口仍可获取的部分评论。</p>
        {job.data.error && <p className="text-rose-600">{job.data.error}</p>}
        <div className="flex gap-2">
          {job.data.canCancel && <Button size="sm" variant="outline" disabled={upload.isPending || action.isPending || job.data.cancelRequested} onClick={() => action.mutate({ id: jobId, value: "cancel" })}>取消后续处理</Button>}
          {job.data.canRollback && <Button size="sm" variant="outline" disabled={action.isPending} onClick={() => { if (window.confirm("回退将恢复本次导入前的共享正文和热评，对所有订阅者生效。确认回退？")) action.mutate({ id: jobId, value: "rollback" }) }}>回退本次导入</Button>}
        </div>
        {!!job.data.chapters?.length && <details><summary className="cursor-pointer">查看章节结果（最多显示 200 章）</summary><ul className="mt-2 max-h-64 space-y-1 overflow-auto">{job.data.chapters.map((chapter) => <li key={chapter.chapterIndex}>{chapter.title}：{chapter.status === "applied" ? "已应用" : chapter.status === "matched" ? (active.has(status) ? "待应用" : "未应用") : chapter.status === "rolled_back" ? "已回退" : "已跳过"}{chapter.reason && ` · ${chapter.reason}`}{chapter.detail.reviewState === "unavailable" && " · 热评暂不可用"}</li>)}</ul></details>}
      </div>}
      {((!open && message) || job.error || eligibility.error) && <p role="alert" className="text-rose-600">{(!open && message) || apiErrorMessage(job.error || eligibility.error)}</p>}
      <Dialog open={open} onOpenChange={(value) => { if (!upload.isPending) setOpen(value) }}>
        <DialogContent><DialogHeader><DialogTitle>上传整本 TXT</DialogTitle><DialogDescription>请选择本书的整本 TXT。每章必须与官方正文或预览对齐，无法校验的章节保留原内容。</DialogDescription></DialogHeader>
          <label className="space-y-2 text-sm">整本 TXT（最大 100 MiB）<input aria-label="整本 TXT 文件" type="file" accept=".txt,text/plain" disabled={Boolean(uploadId) && !uploadEnded} className="block w-full" onChange={(event) => { const selected = event.target.files?.[0] || null; if (uploadEnded) resetFailedUpload(); if (selected && (!selected.size || selected.size > 100 * 1024 * 1024 || !selected.name.toLowerCase().endsWith(".txt"))) { setFile(null); setMessage("请选择不超过 100 MiB 的非空 TXT 文件") } else { setFile(selected); setMessage("") } }} /></label>
          <label className="text-sm">文本编码<select aria-label="文本编码" className="ml-3 rounded border p-2" disabled={Boolean(uploadId) && !uploadEnded} value={encoding} onChange={(event) => { if (uploadEnded) resetFailedUpload(); setEncoding(event.target.value) }}><option value="">自动识别</option><option value="utf-8-sig">UTF-8</option><option value="gb18030">GB18030 / GBK</option><option value="utf-16">UTF-16（带 BOM）</option></select></label>
          <label className="flex gap-2 text-sm"><input type="checkbox" checked={confirmed} disabled={upload.isPending} onChange={(event) => setConfirmed(event.target.checked)} />我确认上传的是这本书，匹配通过后将更新所有订阅者的共享正文和热评。</label>
          {message && <p role="alert" className="text-sm text-rose-600">{message}</p>}
          {file && uploadId && <p role="status">已上传 {Math.floor(receivedBytes / file.size * 100)}%</p>}
          <Button disabled={(!canUpload && !canResume) || !file || !confirmed || action.isPending} onClick={() => {
            const id = uploadId && !uploadEnded ? uploadId : newTxtUploadId()
            if (id !== uploadId) setReceivedBytes(0)
            setUploadId(id); setMessage(""); upload.mutate(id)
          }}>{upload.isPending ? "正在上传…" : canResume ? "继续上传" : "上传并开始匹配"}</Button>
          {canResume && <Button variant="outline" disabled={action.isPending} onClick={() => action.mutate({ id: uploadId, value: "cancel" })}>取消上传</Button>}
        </DialogContent>
      </Dialog>
    </CardContent>
  </Card>
}
