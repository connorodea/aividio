import { type NextRequest, NextResponse } from "next/server"

interface BatchJob {
  id: string
  status: "pending" | "processing" | "completed" | "failed"
  progress: number
  totalItems: number
  completedItems: number
  createdAt: string
  estimatedCompletion: string
  results: Array<{
    id: string
    status: "pending" | "processing" | "completed" | "failed"
    videoUrl?: string
    error?: string
  }>
}

const batchJobs = new Map<string, BatchJob>()

export async function POST(request: NextRequest) {
  try {
    const { items, template, voice, style } = await request.json()

    const jobId = `batch_${Date.now()}_${Math.random().toString(36).substr(2, 9)}`
    const totalItems = items.length

    const job: BatchJob = {
      id: jobId,
      status: "pending",
      progress: 0,
      totalItems,
      completedItems: 0,
      createdAt: new Date().toISOString(),
      estimatedCompletion: new Date(Date.now() + totalItems * 45000).toISOString(), // 45s per video
      results: items.map((item: any, index: number) => ({
        id: `item_${index}`,
        status: "pending",
      })),
    }

    batchJobs.set(jobId, job)

    // Start processing in background
    processBatchJob(jobId, items, template, voice, style)

    return NextResponse.json({ jobId, status: "started" })
  } catch (error) {
    return NextResponse.json({ error: "Failed to start batch job" }, { status: 500 })
  }
}

export async function GET(request: NextRequest) {
  const { searchParams } = new URL(request.url)
  const jobId = searchParams.get("jobId")

  if (!jobId) {
    return NextResponse.json({ error: "Job ID required" }, { status: 400 })
  }

  const job = batchJobs.get(jobId)
  if (!job) {
    return NextResponse.json({ error: "Job not found" }, { status: 404 })
  }

  return NextResponse.json(job)
}

async function processBatchJob(jobId: string, items: any[], template: string, voice: any, style: any) {
  const job = batchJobs.get(jobId)
  if (!job) return

  job.status = "processing"
  batchJobs.set(jobId, job)

  for (let i = 0; i < items.length; i++) {
    const item = items[i]
    job.results[i].status = "processing"
    job.progress = Math.round((i / items.length) * 100)
    batchJobs.set(jobId, job)

    try {
      // Simulate video generation (replace with actual generation logic)
      await new Promise((resolve) => setTimeout(resolve, 3000 + Math.random() * 2000))

      job.results[i] = {
        ...job.results[i],
        status: "completed",
        videoUrl: `/api/videos/batch_${jobId}_${i}.mp4`,
      }
      job.completedItems++
    } catch (error) {
      job.results[i] = {
        ...job.results[i],
        status: "failed",
        error: "Generation failed",
      }
    }

    job.progress = Math.round(((i + 1) / items.length) * 100)
    batchJobs.set(jobId, job)
  }

  job.status = "completed"
  batchJobs.set(jobId, job)
}
