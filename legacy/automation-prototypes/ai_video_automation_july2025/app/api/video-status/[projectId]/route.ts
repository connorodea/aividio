import { type NextRequest, NextResponse } from "next/server"

// This would be shared with the generate-video route in production
const videoJobs = new Map<
  string,
  {
    status: "queued" | "processing" | "completed" | "failed"
    progress: number
    message: string
    outputUrl?: string
    error?: string
    createdAt: Date
  }
>()

export async function GET(request: NextRequest, { params }: { params: { projectId: string } }) {
  try {
    const { projectId } = params

    const job = videoJobs.get(projectId)

    if (!job) {
      return NextResponse.json({ error: "Project not found" }, { status: 404 })
    }

    return NextResponse.json({
      projectId,
      status: job.status,
      progress: job.progress,
      message: job.message,
      outputUrl: job.outputUrl,
      error: job.error,
      createdAt: job.createdAt,
    })
  } catch (error) {
    console.error("Video status check error:", error)
    return NextResponse.json({ error: "Failed to check video status" }, { status: 500 })
  }
}
