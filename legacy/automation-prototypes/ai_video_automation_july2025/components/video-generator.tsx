"use client"

import { useState, useCallback, useEffect } from "react"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Progress } from "@/components/ui/progress"
import { Badge } from "@/components/ui/badge"
import { Alert, AlertDescription } from "@/components/ui/alert"
import {
  Play,
  Download,
  Share2,
  Loader2,
  CheckCircle,
  XCircle,
  Clock,
  Wifi,
  WifiOff,
  Shield,
  ShieldCheck,
  ShieldX,
} from "lucide-react"
import { useWebSocket } from "@/hooks/use-websocket"

interface VideoGeneratorProps {
  script: string
  voiceSettings: any
  visualSettings: any
  audioSettings: any
  outputSettings: any
  onVideoGenerated?: (videoUrl: string) => void
}

interface VideoProgress {
  stage: "preparing" | "generating_audio" | "creating_visuals" | "compositing" | "finalizing" | "complete" | "error"
  progress: number
  message: string
  estimatedTimeRemaining?: number
  outputUrl?: string
  error?: string
}

export function VideoGenerator({
  script,
  voiceSettings,
  visualSettings,
  audioSettings,
  outputSettings,
  onVideoGenerated,
}: VideoGeneratorProps) {
  const [isGenerating, setIsGenerating] = useState(false)
  const [projectId, setProjectId] = useState<string | null>(null)
  const [authToken, setAuthToken] = useState<string | null>(null)
  const [videoProgress, setVideoProgress] = useState<VideoProgress | null>(null)
  const [estimatedTime, setEstimatedTime] = useState<number | null>(null)
  const [generatedVideoUrl, setGeneratedVideoUrl] = useState<string | null>(null)
  const [authError, setAuthError] = useState<string | null>(null)

  // Get auth token on component mount
  useEffect(() => {
    const getAuthToken = async () => {
      try {
        const response = await fetch("/api/auth/me")
        if (response.ok) {
          const data = await response.json()
          // In a real app, you'd get the token from the login response
          // For demo, we'll simulate having a token
          setAuthToken("demo-token-" + data.user.userId)
        }
      } catch (error) {
        console.error("Failed to get auth token:", error)
        setAuthError("Authentication required")
      }
    }

    getAuthToken()
  }, [])

  // WebSocket connection for real-time updates
  const { isConnected, isAuthenticated, connectionStatus } = useWebSocket({
    projectId: projectId || "",
    authToken: authToken || undefined,
    onProgress: useCallback(
      (progress: VideoProgress) => {
        console.log("Progress update:", progress)
        setVideoProgress(progress)

        if (progress.stage === "complete" && progress.outputUrl) {
          setGeneratedVideoUrl(progress.outputUrl)
          setIsGenerating(false)
          onVideoGenerated?.(progress.outputUrl)
        }
      },
      [onVideoGenerated],
    ),
    onComplete: useCallback(
      (data: any) => {
        console.log("Video generation completed:", data)
        setGeneratedVideoUrl(data.outputUrl)
        setIsGenerating(false)
        onVideoGenerated?.(data.outputUrl)
      },
      [onVideoGenerated],
    ),
    onError: useCallback((error: string) => {
      console.error("Video generation error:", error)
      setVideoProgress({
        stage: "error",
        progress: 0,
        message: `Error: ${error}`,
        error,
      })
      setIsGenerating(false)
    }, []),
    onAuthRequired: useCallback(() => {
      setAuthError("Authentication required. Please log in.")
    }, []),
    onAuthSuccess: useCallback((data: any) => {
      console.log("WebSocket authenticated:", data)
      setAuthError(null)
    }, []),
    onAuthFailed: useCallback((error: string) => {
      setAuthError(`Authentication failed: ${error}`)
    }, []),
  })

  const generateVideo = async () => {
    if (!script.trim() || !authToken) return

    setIsGenerating(true)
    setVideoProgress(null)
    setGeneratedVideoUrl(null)
    setAuthError(null)

    try {
      const response = await fetch("/api/generate-video", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          script,
          audioUrl: "/temp/synthesized-audio.wav",
          voiceSettings,
          visualSettings,
          audioSettings,
          outputSettings,
        }),
      })

      const data = await response.json()

      if (data.success) {
        setProjectId(data.projectId)

        // Estimate completion time based on script length
        const wordCount = script.split(" ").length
        const estimatedMinutes = Math.ceil(wordCount / 50)
        setEstimatedTime(estimatedMinutes)

        // Initial progress state
        setVideoProgress({
          stage: "preparing",
          progress: 0,
          message: "Starting video generation...",
          estimatedTimeRemaining: estimatedMinutes * 60,
        })
      } else {
        throw new Error(data.error || "Failed to start video generation")
      }
    } catch (error) {
      console.error("Video generation error:", error)
      setIsGenerating(false)
      setVideoProgress({
        stage: "error",
        progress: 0,
        message: error instanceof Error ? error.message : "Unknown error",
        error: error instanceof Error ? error.message : "Unknown error",
      })
    }
  }

  const getStatusIcon = () => {
    if (!videoProgress) return null

    switch (videoProgress.stage) {
      case "preparing":
        return <Clock className="w-4 h-4 text-yellow-500" />
      case "generating_audio":
      case "creating_visuals":
      case "compositing":
      case "finalizing":
        return <Loader2 className="w-4 h-4 text-blue-500 animate-spin" />
      case "complete":
        return <CheckCircle className="w-4 h-4 text-green-500" />
      case "error":
        return <XCircle className="w-4 h-4 text-red-500" />
      default:
        return null
    }
  }

  const getStatusColor = () => {
    if (!videoProgress) return "default"

    switch (videoProgress.stage) {
      case "preparing":
        return "secondary"
      case "generating_audio":
      case "creating_visuals":
      case "compositing":
      case "finalizing":
        return "default"
      case "complete":
        return "default"
      case "error":
        return "destructive"
      default:
        return "default"
    }
  }

  const getAuthIcon = () => {
    switch (connectionStatus) {
      case "authenticated":
        return <ShieldCheck className="w-3 h-3 text-green-500" />
      case "auth_required":
        return <ShieldX className="w-3 h-3 text-red-500" />
      case "connecting":
        return <Shield className="w-3 h-3 text-yellow-500" />
      default:
        return <Shield className="w-3 h-3 text-gray-500" />
    }
  }

  const formatTime = (seconds: number) => {
    const mins = Math.floor(seconds / 60)
    const secs = seconds % 60
    return `${mins}:${secs.toString().padStart(2, "0")}`
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center justify-between">
          <span>Secure Video Generation</span>
          <div className="flex items-center gap-2">
            {/* Authentication status */}
            <Badge variant="outline" className="flex items-center gap-1">
              {getAuthIcon()}
              {connectionStatus.replace("_", " ")}
            </Badge>

            {/* Connection status indicator */}
            {projectId && (
              <Badge variant="outline" className="flex items-center gap-1">
                {isConnected ? (
                  <Wifi className="w-3 h-3 text-green-500" />
                ) : (
                  <WifiOff className="w-3 h-3 text-red-500" />
                )}
                {isConnected ? "connected" : "disconnected"}
              </Badge>
            )}

            {/* Generation status */}
            {videoProgress && (
              <Badge variant={getStatusColor() as any} className="flex items-center gap-1">
                {getStatusIcon()}
                {videoProgress.stage.replace("_", " ").charAt(0).toUpperCase() +
                  videoProgress.stage.replace("_", " ").slice(1)}
              </Badge>
            )}
          </div>
        </CardTitle>
        <CardDescription>
          Generate your video with AI-powered processing, real-time updates, and secure authentication
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {/* Authentication Error */}
        {authError && (
          <Alert variant="destructive">
            <ShieldX className="h-4 w-4" />
            <AlertDescription>{authError}</AlertDescription>
          </Alert>
        )}

        {!isGenerating && !videoProgress && (
          <Button
            onClick={generateVideo}
            disabled={!script.trim() || !authToken || !!authError}
            className="w-full bg-gradient-to-r from-purple-600 to-blue-600 hover:from-purple-700 hover:to-blue-700"
          >
            <Play className="w-4 h-4 mr-2" />
            Generate Secure Video
          </Button>
        )}

        {isGenerating && videoProgress && (
          <div className="space-y-4">
            <div className="space-y-2">
              <div className="flex items-center justify-between text-sm">
                <span>{videoProgress.message}</span>
                <span>{Math.round(videoProgress.progress)}%</span>
              </div>
              <Progress value={videoProgress.progress} className="w-full" />
            </div>

            {videoProgress.estimatedTimeRemaining && videoProgress.estimatedTimeRemaining > 0 && (
              <Alert>
                <Clock className="h-4 w-4" />
                <AlertDescription>
                  Estimated time remaining: {formatTime(videoProgress.estimatedTimeRemaining)}
                </AlertDescription>
              </Alert>
            )}

            <div className="text-sm text-gray-600">
              <div className="grid grid-cols-2 gap-4">
                <div>
                  <span className="font-medium">Quality:</span> {outputSettings.quality}
                </div>
                <div>
                  <span className="font-medium">Format:</span> {outputSettings.format.toUpperCase()}
                </div>
                <div>
                  <span className="font-medium">Aspect Ratio:</span> {outputSettings.aspectRatio}
                </div>
                <div>
                  <span className="font-medium">Script Length:</span> {script.split(" ").length} words
                </div>
              </div>
            </div>

            {/* Real-time connection status */}
            <div className="flex items-center justify-between text-xs text-gray-500">
              <span>Project ID: {projectId?.slice(0, 8)}...</span>
              <span className="flex items-center gap-1">
                {isAuthenticated ? (
                  <>
                    <div className="w-2 h-2 bg-green-500 rounded-full animate-pulse"></div>
                    Secure connection
                  </>
                ) : (
                  <>
                    <div className="w-2 h-2 bg-red-500 rounded-full"></div>
                    Authenticating...
                  </>
                )}
              </span>
            </div>
          </div>
        )}

        {generatedVideoUrl && (
          <div className="space-y-4">
            <Alert>
              <CheckCircle className="h-4 w-4" />
              <AlertDescription>Your video has been generated successfully!</AlertDescription>
            </Alert>

            <div className="aspect-video bg-black rounded-lg flex items-center justify-center relative overflow-hidden">
              <video
                src={generatedVideoUrl}
                className="w-full h-full object-cover"
                controls
                poster="/placeholder.svg?height=400&width=600"
              />
            </div>

            <div className="flex space-x-2">
              <Button className="flex-1" asChild>
                <a href={generatedVideoUrl} download>
                  <Download className="w-4 h-4 mr-2" />
                  Download
                </a>
              </Button>
              <Button variant="outline" className="flex-1 bg-transparent">
                <Share2 className="w-4 h-4 mr-2" />
                Share
              </Button>
            </div>
          </div>
        )}

        {videoProgress?.stage === "error" && (
          <Alert variant="destructive">
            <XCircle className="h-4 w-4" />
            <AlertDescription>Video generation failed: {videoProgress.error || videoProgress.message}</AlertDescription>
          </Alert>
        )}
      </CardContent>
    </Card>
  )
}
