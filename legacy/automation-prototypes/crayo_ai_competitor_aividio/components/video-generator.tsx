"use client"

import { useState } from "react"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Progress } from "@/components/ui/progress"
import { Play, Download, Share, RefreshCw, Wand2 } from "lucide-react"
import Image from "next/image"

interface VideoGeneratorProps {
  template: string
  content: any
  voice: any
  style: any
}

interface GenerationStep {
  step: string
  progress: number
  completed: boolean
  videoUrl?: string
  thumbnailUrl?: string
  duration?: number
  size?: string
}

export function VideoGenerator({ template, content, voice, style }: VideoGeneratorProps) {
  const [isGenerating, setIsGenerating] = useState(false)
  const [currentStep, setCurrentStep] = useState<GenerationStep | null>(null)
  const [generatedVideo, setGeneratedVideo] = useState<any>(null)

  const startGeneration = async () => {
    setIsGenerating(true)
    setCurrentStep(null)
    setGeneratedVideo(null)

    try {
      const response = await fetch("/api/generate-video", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ template, content, voice, style }),
      })

      const reader = response.body?.getReader()
      const decoder = new TextDecoder()

      while (reader) {
        const { done, value } = await reader.read()
        if (done) break

        const chunk = decoder.decode(value)
        const lines = chunk.split("\n")

        for (const line of lines) {
          if (line.startsWith("data: ")) {
            try {
              const data = JSON.parse(line.slice(6))
              setCurrentStep(data)

              if (data.completed && data.videoUrl) {
                setGeneratedVideo(data)
                setIsGenerating(false)
              }
            } catch (e) {
              console.error("Error parsing SSE data:", e)
            }
          }
        }
      }
    } catch (error) {
      console.error("Generation failed:", error)
      setIsGenerating(false)
    }
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center">
          <Wand2 className="w-5 h-5 mr-2 text-purple-600" />
          AI Video Generator
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-6">
        {!isGenerating && !generatedVideo && (
          <Button
            onClick={startGeneration}
            className="w-full bg-gradient-to-r from-purple-600 to-blue-600 hover:from-purple-700 hover:to-blue-700"
            size="lg"
          >
            <Wand2 className="w-4 h-4 mr-2" />
            Generate Viral Clip
          </Button>
        )}

        {isGenerating && currentStep && (
          <div className="space-y-4">
            <div className="text-center">
              <div className="flex items-center justify-center mb-4">
                <RefreshCw className="w-6 h-6 animate-spin text-purple-600 mr-2" />
                <span className="font-semibold">Creating your viral clip...</span>
              </div>
              <Progress value={currentStep.progress} className="w-full mb-2" />
              <p className="text-sm text-gray-600">{currentStep.step}</p>
              <p className="text-xs text-gray-500 mt-1">{currentStep.progress}% complete</p>
            </div>
          </div>
        )}

        {generatedVideo && (
          <div className="space-y-4">
            <div className="bg-green-50 border border-green-200 rounded-lg p-4">
              <h3 className="font-semibold text-green-800 mb-2">🎉 Your viral clip is ready!</h3>
              <p className="text-sm text-green-700">
                Your video has been generated successfully. Preview it below and download when ready.
              </p>
            </div>

            {/* Video Preview */}
            <div className="bg-black rounded-lg aspect-[9/16] max-w-xs mx-auto relative overflow-hidden">
              <Image
                src={generatedVideo.thumbnailUrl || "/placeholder.svg?height=600&width=338"}
                alt="Generated video preview"
                width={338}
                height={600}
                className="rounded-lg object-cover w-full h-full"
              />
              <Button
                size="sm"
                className="absolute top-1/2 left-1/2 transform -translate-x-1/2 -translate-y-1/2 bg-white/20 backdrop-blur-sm hover:bg-white/30"
              >
                <Play className="w-4 h-4" />
              </Button>
              <div className="absolute bottom-4 left-4 right-4">
                <div className="bg-black/50 backdrop-blur-sm rounded-lg p-2 text-white text-xs">
                  <div className="flex justify-between items-center">
                    <span>Duration: {generatedVideo.duration}s</span>
                    <span>Size: {generatedVideo.size}</span>
                  </div>
                </div>
              </div>
            </div>

            <div className="grid grid-cols-2 gap-4">
              <Button className="bg-transparent" variant="outline">
                <Download className="w-4 h-4 mr-2" />
                Download HD
              </Button>
              <Button>
                <Share className="w-4 h-4 mr-2" />
                Share
              </Button>
            </div>

            <div className="flex justify-center">
              <Button
                onClick={startGeneration}
                variant="ghost"
                size="sm"
                className="text-purple-600 hover:text-purple-700"
              >
                <RefreshCw className="w-4 h-4 mr-2" />
                Generate Another Version
              </Button>
            </div>
          </div>
        )}
      </CardContent>
    </Card>
  )
}
