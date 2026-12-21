import { type NextRequest, NextResponse } from "next/server"
import { VideoProcessor, type VideoGenerationOptions } from "@/lib/video-processor"
import { wsManager } from "@/lib/websocket-manager"
import { getCurrentUser } from "@/lib/auth"
import { v4 as uuidv4 } from "uuid"

export async function POST(request: NextRequest) {
  try {
    // Authenticate user
    const user = await getCurrentUser()
    if (!user) {
      return NextResponse.json({ error: "Authentication required" }, { status: 401 })
    }

    const options: VideoGenerationOptions = await request.json()

    // Validate required fields
    if (!options.script || !options.audioUrl) {
      return NextResponse.json({ error: "Script and audio URL are required" }, { status: 400 })
    }

    // Generate unique project ID
    const projectId = uuidv4()

    // Grant project access to the user
    if (user.projectAccess) {
      user.projectAccess.push(projectId)
    } else {
      user.projectAccess = [projectId]
    }

    // Send immediate response with project ID and WebSocket info
    const response = NextResponse.json({
      success: true,
      projectId,
      message: "Video generation started",
      websocketUrl: `/api/ws?projectId=${projectId}`,
      user: {
        userId: user.userId,
        email: user.email,
        role: user.role,
      },
    })

    // Start video generation asynchronously
    processVideoGeneration(projectId, options, user.userId)

    return response
  } catch (error) {
    console.error("Video generation request error:", error)
    return NextResponse.json({ error: "Failed to start video generation" }, { status: 500 })
  }
}

async function processVideoGeneration(projectId: string, options: VideoGenerationOptions, userId: string) {
  const processor = new VideoProcessor()

  try {
    console.log(`Starting video generation for project ${projectId} by user ${userId}`)

    // Initial status broadcast
    wsManager.broadcastProgress(projectId, {
      stage: "preparing",
      progress: 0,
      message: "Initializing video generation...",
      estimatedTimeRemaining: 120,
    })

    const outputUrl = await processor.generateVideo(projectId, options)

    console.log(`Video generation completed for project ${projectId}: ${outputUrl}`)
  } catch (error) {
    console.error(`Video generation failed for project ${projectId}:`, error)

    const errorMessage = error instanceof Error ? error.message : "Unknown error"
    wsManager.broadcastError(projectId, errorMessage)
  }
}
