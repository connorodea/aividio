"use client"

import { useState } from "react"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { Badge } from "@/components/ui/badge"
import { ArrowLeft, Sparkles } from "lucide-react"
import Link from "next/link"
import { RedditFetcher } from "@/components/reddit-fetcher"
import { VoiceSelector } from "@/components/voice-selector"
import { VideoGenerator } from "@/components/video-generator"

export default function EnhancedCreatePage() {
  const [selectedTemplate, setSelectedTemplate] = useState("reddit-story")
  const [content, setContent] = useState<any>(null)
  const [voice, setVoice] = useState<any>(null)
  const [style, setStyle] = useState<any>({
    aspectRatio: "9:16",
    duration: "auto",
    subtitleStyle: "modern",
  })

  return (
    <div className="min-h-screen bg-gray-50">
      {/* Header */}
      <header className="bg-white border-b">
        <div className="px-6 py-4 flex items-center justify-between">
          <div className="flex items-center space-x-4">
            <Button variant="ghost" size="sm" asChild>
              <Link href="/dashboard">
                <ArrowLeft className="w-4 h-4 mr-2" />
                Back to Dashboard
              </Link>
            </Button>
            <div className="flex items-center space-x-2">
              <Sparkles className="w-6 h-6 text-purple-600" />
              <span className="text-xl font-bold">Enhanced Video Creator</span>
            </div>
          </div>
          <Badge className="bg-purple-100 text-purple-700">Pro Features</Badge>
        </div>
      </header>

      <div className="container mx-auto px-6 py-8 max-w-7xl">
        <div className="grid lg:grid-cols-2 gap-8">
          {/* Left Panel - Content & Voice */}
          <div className="space-y-6">
            <Tabs defaultValue="content" className="space-y-6">
              <TabsList className="grid w-full grid-cols-2">
                <TabsTrigger value="content">Content Source</TabsTrigger>
                <TabsTrigger value="voice">Voice & Audio</TabsTrigger>
              </TabsList>

              <TabsContent value="content">
                <RedditFetcher onContentFetched={setContent} />
              </TabsContent>

              <TabsContent value="voice">
                <VoiceSelector onVoiceChange={setVoice} />
              </TabsContent>
            </Tabs>
          </div>

          {/* Right Panel - Generation */}
          <div className="space-y-6">
            <VideoGenerator template={selectedTemplate} content={content} voice={voice} style={style} />

            {/* Quick Stats */}
            <Card>
              <CardHeader>
                <CardTitle className="text-lg">Generation Stats</CardTitle>
              </CardHeader>
              <CardContent>
                <div className="grid grid-cols-2 gap-4 text-sm">
                  <div>
                    <span className="text-gray-600">Content Ready:</span>
                    <Badge className={content ? "bg-green-100 text-green-700 ml-2" : "bg-gray-100 text-gray-600 ml-2"}>
                      {content ? "✓ Yes" : "✗ No"}
                    </Badge>
                  </div>
                  <div>
                    <span className="text-gray-600">Voice Selected:</span>
                    <Badge className={voice ? "bg-green-100 text-green-700 ml-2" : "bg-gray-100 text-gray-600 ml-2"}>
                      {voice ? "✓ Yes" : "✗ No"}
                    </Badge>
                  </div>
                  <div>
                    <span className="text-gray-600">Estimated Duration:</span>
                    <span className="ml-2 font-medium">{content ? `${content.estimatedDuration}s` : "N/A"}</span>
                  </div>
                  <div>
                    <span className="text-gray-600">Output Format:</span>
                    <span className="ml-2 font-medium">9:16 MP4</span>
                  </div>
                </div>
              </CardContent>
            </Card>
          </div>
        </div>
      </div>
    </div>
  )
}
