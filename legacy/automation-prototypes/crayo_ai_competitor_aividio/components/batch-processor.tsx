"use client"

import { useState } from "react"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Textarea } from "@/components/ui/textarea"
import { Progress } from "@/components/ui/progress"
import { Badge } from "@/components/ui/badge"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { Upload, Play, Download, CheckCircle, XCircle, Clock, Zap, FileText } from "lucide-react"

interface BatchJob {
  id: string
  status: "pending" | "processing" | "completed" | "failed"
  progress: number
  totalItems: number
  completedItems: number
  estimatedCompletion: string
  results: Array<{
    id: string
    status: "pending" | "processing" | "completed" | "failed"
    videoUrl?: string
    error?: string
  }>
}

export function BatchProcessor() {
  const [urls, setUrls] = useState("")
  const [currentJob, setCurrentJob] = useState<BatchJob | null>(null)
  const [isProcessing, setIsProcessing] = useState(false)

  const startBatchJob = async () => {
    const urlList = urls.split("\n").filter((url) => url.trim())
    if (urlList.length === 0) return

    setIsProcessing(true)

    try {
      const response = await fetch("/api/batch-process", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          items: urlList.map((url) => ({ url: url.trim() })),
          template: "reddit-story",
          voice: { voice: "sarah-young", speed: 1.0, pitch: 1.0 },
          style: { aspectRatio: "9:16", duration: "auto" },
        }),
      })

      const { jobId } = await response.json()
      pollJobStatus(jobId)
    } catch (error) {
      console.error("Failed to start batch job:", error)
      setIsProcessing(false)
    }
  }

  const pollJobStatus = async (jobId: string) => {
    const poll = async () => {
      try {
        const response = await fetch(`/api/batch-process?jobId=${jobId}`)
        const job = await response.json()
        setCurrentJob(job)

        if (job.status === "processing") {
          setTimeout(poll, 2000) // Poll every 2 seconds
        } else {
          setIsProcessing(false)
        }
      } catch (error) {
        console.error("Failed to poll job status:", error)
        setIsProcessing(false)
      }
    }

    poll()
  }

  const getStatusIcon = (status: string) => {
    switch (status) {
      case "completed":
        return <CheckCircle className="w-4 h-4 text-green-500" />
      case "failed":
        return <XCircle className="w-4 h-4 text-red-500" />
      case "processing":
        return <Play className="w-4 h-4 text-blue-500 animate-pulse" />
      default:
        return <Clock className="w-4 h-4 text-gray-400" />
    }
  }

  const formatTime = (isoString: string) => {
    return new Date(isoString).toLocaleTimeString()
  }

  return (
    <div className="space-y-6">
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center">
            <Zap className="w-5 h-5 mr-2 text-orange-600" />
            Batch Video Generator
          </CardTitle>
        </CardHeader>
        <CardContent>
          <Tabs defaultValue="reddit" className="space-y-4">
            <TabsList>
              <TabsTrigger value="reddit">Reddit URLs</TabsTrigger>
              <TabsTrigger value="text">Text Content</TabsTrigger>
              <TabsTrigger value="upload">Upload File</TabsTrigger>
            </TabsList>

            <TabsContent value="reddit" className="space-y-4">
              <div>
                <label className="block text-sm font-medium mb-2">Reddit Post URLs (one per line)</label>
                <Textarea
                  placeholder={`https://reddit.com/r/AmItheAsshole/comments/abc123/...
https://reddit.com/r/relationship_advice/comments/def456/...
https://reddit.com/r/tifu/comments/ghi789/...`}
                  value={urls}
                  onChange={(e) => setUrls(e.target.value)}
                  className="min-h-[200px]"
                />
                <p className="text-sm text-gray-500 mt-2">
                  Add up to 50 Reddit URLs. Each will be converted into a viral video.
                </p>
              </div>

              <div className="flex items-center justify-between">
                <div className="text-sm text-gray-600">
                  {urls.split("\n").filter((url) => url.trim()).length} URLs ready
                </div>
                <Button
                  onClick={startBatchJob}
                  disabled={isProcessing || !urls.trim()}
                  className="bg-orange-600 hover:bg-orange-700"
                >
                  {isProcessing ? (
                    <>
                      <Play className="w-4 h-4 mr-2 animate-pulse" />
                      Processing...
                    </>
                  ) : (
                    <>
                      <Zap className="w-4 h-4 mr-2" />
                      Start Batch Generation
                    </>
                  )}
                </Button>
              </div>
            </TabsContent>

            <TabsContent value="text" className="space-y-4">
              <div>
                <label className="block text-sm font-medium mb-2">Text Content (separate with "---")</label>
                <Textarea
                  placeholder={`Story 1: AITA for not sharing my lottery winnings?
I won $50,000 and my family wants me to share...

---

Story 2: My roommate ate my food again
This is the third time this week...`}
                  className="min-h-[200px]"
                />
              </div>
            </TabsContent>

            <TabsContent value="upload" className="space-y-4">
              <div className="border-2 border-dashed border-gray-300 rounded-lg p-8 text-center">
                <Upload className="w-8 h-8 text-gray-400 mx-auto mb-4" />
                <p className="text-gray-600 mb-2">Upload CSV or TXT file</p>
                <p className="text-sm text-gray-500">Supports CSV with URLs or text content</p>
                <Button variant="outline" className="mt-4 bg-transparent">
                  <FileText className="w-4 h-4 mr-2" />
                  Choose File
                </Button>
              </div>
            </TabsContent>
          </Tabs>
        </CardContent>
      </Card>

      {/* Job Status */}
      {currentJob && (
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center justify-between">
              <span>Batch Job Status</span>
              <Badge
                className={
                  currentJob.status === "completed"
                    ? "bg-green-100 text-green-700"
                    : currentJob.status === "processing"
                      ? "bg-blue-100 text-blue-700"
                      : currentJob.status === "failed"
                        ? "bg-red-100 text-red-700"
                        : "bg-gray-100 text-gray-700"
                }
              >
                {currentJob.status}
              </Badge>
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div>
              <div className="flex justify-between text-sm mb-2">
                <span>Progress</span>
                <span>
                  {currentJob.completedItems} / {currentJob.totalItems}
                </span>
              </div>
              <Progress value={currentJob.progress} className="h-2" />
            </div>

            {currentJob.status === "processing" && (
              <div className="text-sm text-gray-600">
                <Clock className="w-4 h-4 inline mr-1" />
                Estimated completion: {formatTime(currentJob.estimatedCompletion)}
              </div>
            )}

            {/* Results List */}
            <div className="space-y-2 max-h-60 overflow-y-auto">
              {currentJob.results.map((result, index) => (
                <div key={result.id} className="flex items-center justify-between p-3 bg-gray-50 rounded-lg">
                  <div className="flex items-center space-x-3">
                    {getStatusIcon(result.status)}
                    <span className="text-sm">Video {index + 1}</span>
                  </div>
                  <div className="flex items-center space-x-2">
                    {result.status === "completed" && result.videoUrl && (
                      <Button size="sm" variant="outline">
                        <Download className="w-3 h-3 mr-1" />
                        Download
                      </Button>
                    )}
                    {result.status === "failed" && result.error && (
                      <span className="text-xs text-red-600">{result.error}</span>
                    )}
                  </div>
                </div>
              ))}
            </div>

            {currentJob.status === "completed" && (
              <div className="flex justify-center">
                <Button className="bg-green-600 hover:bg-green-700">
                  <Download className="w-4 h-4 mr-2" />
                  Download All Videos
                </Button>
              </div>
            )}
          </CardContent>
        </Card>
      )}
    </div>
  )
}
