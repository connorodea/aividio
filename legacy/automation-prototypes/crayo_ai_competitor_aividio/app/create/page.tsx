"use client"

import { useState } from "react"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Textarea } from "@/components/ui/textarea"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { Badge } from "@/components/ui/badge"
import { Progress } from "@/components/ui/progress"
import {
  Play,
  MessageSquare,
  Mic,
  ImageIcon,
  Video,
  Wand2,
  Download,
  Share,
  Settings,
  ArrowLeft,
  Sparkles,
} from "lucide-react"
import Link from "next/link"
import Image from "next/image"

export default function CreatePage() {
  const [selectedTemplate, setSelectedTemplate] = useState("fake-text")
  const [isGenerating, setIsGenerating] = useState(false)
  const [progress, setProgress] = useState(0)

  const templates = [
    {
      id: "fake-text",
      name: "Fake Text Conversation",
      description: "Create viral text message conversations",
      icon: MessageSquare,
      popular: true,
    },
    {
      id: "reddit-story",
      name: "Reddit Story",
      description: "Turn Reddit posts into engaging videos",
      icon: Video,
      popular: true,
    },
    {
      id: "ai-voice",
      name: "AI Voiceover",
      description: "Generate professional voiceovers",
      icon: Mic,
      popular: false,
    },
    {
      id: "split-screen",
      name: "Split Screen",
      description: "Combine content with gameplay",
      icon: ImageIcon,
      popular: false,
    },
  ]

  const handleGenerate = () => {
    setIsGenerating(true)
    setProgress(0)

    // Simulate generation progress
    const interval = setInterval(() => {
      setProgress((prev) => {
        if (prev >= 100) {
          clearInterval(interval)
          setIsGenerating(false)
          return 100
        }
        return prev + 10
      })
    }, 500)
  }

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
              <div className="w-8 h-8 bg-gradient-to-r from-purple-600 to-blue-600 rounded-lg flex items-center justify-center">
                <Play className="w-4 h-4 text-white" />
              </div>
              <span className="text-xl font-bold bg-gradient-to-r from-purple-600 to-blue-600 bg-clip-text text-transparent">
                AiVidio
              </span>
            </div>
          </div>
          <div className="flex items-center space-x-4">
            <Badge variant="secondary">Pro Plan</Badge>
            <Button size="sm" variant="outline">
              <Settings className="w-4 h-4" />
            </Button>
          </div>
        </div>
      </header>

      <div className="container mx-auto px-6 py-8 max-w-6xl">
        <div className="grid lg:grid-cols-3 gap-8">
          {/* Left Panel - Template Selection */}
          <div className="lg:col-span-1">
            <Card>
              <CardHeader>
                <CardTitle className="flex items-center">
                  <Sparkles className="w-5 h-5 mr-2 text-purple-600" />
                  Choose Template
                </CardTitle>
                <CardDescription>Select a viral video format to get started</CardDescription>
              </CardHeader>
              <CardContent className="space-y-3">
                {templates.map((template) => {
                  const Icon = template.icon
                  return (
                    <div
                      key={template.id}
                      className={`p-4 rounded-lg border-2 cursor-pointer transition-all ${
                        selectedTemplate === template.id
                          ? "border-purple-500 bg-purple-50"
                          : "border-gray-200 hover:border-gray-300"
                      }`}
                      onClick={() => setSelectedTemplate(template.id)}
                    >
                      <div className="flex items-start space-x-3">
                        <Icon className="w-5 h-5 text-purple-600 mt-0.5" />
                        <div className="flex-1">
                          <div className="flex items-center space-x-2">
                            <h3 className="font-semibold text-sm">{template.name}</h3>
                            {template.popular && (
                              <Badge className="bg-orange-100 text-orange-700 text-xs">Popular</Badge>
                            )}
                          </div>
                          <p className="text-xs text-gray-600 mt-1">{template.description}</p>
                        </div>
                      </div>
                    </div>
                  )
                })}
              </CardContent>
            </Card>
          </div>

          {/* Center Panel - Content Creation */}
          <div className="lg:col-span-2">
            <Card>
              <CardHeader>
                <CardTitle>Create Your Viral Clip</CardTitle>
                <CardDescription>Fill in the details and let AI do the magic</CardDescription>
              </CardHeader>
              <CardContent>
                <Tabs defaultValue="content" className="space-y-6">
                  <TabsList className="grid w-full grid-cols-3">
                    <TabsTrigger value="content">Content</TabsTrigger>
                    <TabsTrigger value="voice">Voice & Audio</TabsTrigger>
                    <TabsTrigger value="style">Style & Effects</TabsTrigger>
                  </TabsList>

                  <TabsContent value="content" className="space-y-6">
                    {selectedTemplate === "fake-text" && (
                      <div className="space-y-4">
                        <div>
                          <Label htmlFor="conversation">Conversation Script</Label>
                          <Textarea
                            id="conversation"
                            placeholder="Person 1: Hey, did you hear about the new AI tool?&#10;Person 2: No, what about it?&#10;Person 1: It can create viral videos in seconds!"
                            className="min-h-[200px] mt-2"
                          />
                        </div>
                        <div className="grid grid-cols-2 gap-4">
                          <div>
                            <Label htmlFor="person1">Person 1 Name</Label>
                            <Input id="person1" placeholder="Alex" className="mt-2" />
                          </div>
                          <div>
                            <Label htmlFor="person2">Person 2 Name</Label>
                            <Input id="person2" placeholder="Jordan" className="mt-2" />
                          </div>
                        </div>
                      </div>
                    )}

                    {selectedTemplate === "reddit-story" && (
                      <div className="space-y-4">
                        <div>
                          <Label htmlFor="reddit-url">Reddit Post URL</Label>
                          <Input
                            id="reddit-url"
                            placeholder="https://reddit.com/r/AmItheAsshole/comments/..."
                            className="mt-2"
                          />
                          <p className="text-sm text-gray-500 mt-1">Or paste the story text directly below</p>
                        </div>
                        <div>
                          <Label htmlFor="story-text">Story Text (Optional)</Label>
                          <Textarea
                            id="story-text"
                            placeholder="AITA for not wanting to share my lottery winnings with my family?..."
                            className="min-h-[150px] mt-2"
                          />
                        </div>
                        <div>
                          <Label htmlFor="background-game">Background Gameplay</Label>
                          <Select>
                            <SelectTrigger className="mt-2">
                              <SelectValue placeholder="Choose background video" />
                            </SelectTrigger>
                            <SelectContent>
                              <SelectItem value="minecraft">Minecraft Parkour</SelectItem>
                              <SelectItem value="subway">Subway Surfers</SelectItem>
                              <SelectItem value="gta">GTA V Driving</SelectItem>
                              <SelectItem value="satisfying">Satisfying Videos</SelectItem>
                            </SelectContent>
                          </Select>
                        </div>
                      </div>
                    )}
                  </TabsContent>

                  <TabsContent value="voice" className="space-y-6">
                    <div className="grid grid-cols-2 gap-4">
                      <div>
                        <Label htmlFor="voice-type">Voice Type</Label>
                        <Select>
                          <SelectTrigger className="mt-2">
                            <SelectValue placeholder="Select voice" />
                          </SelectTrigger>
                          <SelectContent>
                            <SelectItem value="male-young">Male - Young & Energetic</SelectItem>
                            <SelectItem value="female-warm">Female - Warm & Friendly</SelectItem>
                            <SelectItem value="male-deep">Male - Deep & Authoritative</SelectItem>
                            <SelectItem value="female-professional">Female - Professional</SelectItem>
                          </SelectContent>
                        </Select>
                      </div>
                      <div>
                        <Label htmlFor="language">Language</Label>
                        <Select>
                          <SelectTrigger className="mt-2">
                            <SelectValue placeholder="Select language" />
                          </SelectTrigger>
                          <SelectContent>
                            <SelectItem value="en-us">🇺🇸 English (US)</SelectItem>
                            <SelectItem value="en-uk">🇬🇧 English (UK)</SelectItem>
                            <SelectItem value="es">🇪🇸 Spanish</SelectItem>
                            <SelectItem value="fr">🇫🇷 French</SelectItem>
                            <SelectItem value="de">🇩🇪 German</SelectItem>
                            <SelectItem value="it">🇮🇹 Italian</SelectItem>
                          </SelectContent>
                        </Select>
                      </div>
                    </div>
                    <div>
                      <Label htmlFor="background-music">Background Music</Label>
                      <Select>
                        <SelectTrigger className="mt-2">
                          <SelectValue placeholder="Choose background music" />
                        </SelectTrigger>
                        <SelectContent>
                          <SelectItem value="none">No Music</SelectItem>
                          <SelectItem value="upbeat">Upbeat & Energetic</SelectItem>
                          <SelectItem value="chill">Chill & Relaxed</SelectItem>
                          <SelectItem value="dramatic">Dramatic & Intense</SelectItem>
                          <SelectItem value="trending">Trending TikTok Sound</SelectItem>
                        </SelectContent>
                      </Select>
                    </div>
                  </TabsContent>

                  <TabsContent value="style" className="space-y-6">
                    <div className="grid grid-cols-2 gap-4">
                      <div>
                        <Label htmlFor="aspect-ratio">Aspect Ratio</Label>
                        <Select>
                          <SelectTrigger className="mt-2">
                            <SelectValue placeholder="Select ratio" />
                          </SelectTrigger>
                          <SelectContent>
                            <SelectItem value="9:16">9:16 (TikTok/Shorts)</SelectItem>
                            <SelectItem value="1:1">1:1 (Instagram)</SelectItem>
                            <SelectItem value="16:9">16:9 (YouTube)</SelectItem>
                          </SelectContent>
                        </Select>
                      </div>
                      <div>
                        <Label htmlFor="duration">Max Duration</Label>
                        <Select>
                          <SelectTrigger className="mt-2">
                            <SelectValue placeholder="Select duration" />
                          </SelectTrigger>
                          <SelectContent>
                            <SelectItem value="30">30 seconds</SelectItem>
                            <SelectItem value="60">60 seconds</SelectItem>
                            <SelectItem value="90">90 seconds</SelectItem>
                            <SelectItem value="auto">Auto (based on content)</SelectItem>
                          </SelectContent>
                        </Select>
                      </div>
                    </div>
                    <div>
                      <Label htmlFor="subtitle-style">Subtitle Style</Label>
                      <Select>
                        <SelectTrigger className="mt-2">
                          <SelectValue placeholder="Choose subtitle style" />
                        </SelectTrigger>
                        <SelectContent>
                          <SelectItem value="modern">Modern & Clean</SelectItem>
                          <SelectItem value="bold">Bold & Colorful</SelectItem>
                          <SelectItem value="minimal">Minimal</SelectItem>
                          <SelectItem value="gaming">Gaming Style</SelectItem>
                        </SelectContent>
                      </Select>
                    </div>
                  </TabsContent>
                </Tabs>

                {/* Generation Section */}
                <div className="border-t pt-6 mt-6">
                  {!isGenerating && progress < 100 && (
                    <Button
                      onClick={handleGenerate}
                      className="w-full bg-gradient-to-r from-purple-600 to-blue-600 hover:from-purple-700 hover:to-blue-700"
                      size="lg"
                    >
                      <Wand2 className="w-4 h-4 mr-2" />
                      Generate Viral Clip
                    </Button>
                  )}

                  {isGenerating && (
                    <div className="space-y-4">
                      <div className="text-center">
                        <h3 className="font-semibold mb-2">Creating your viral clip...</h3>
                        <Progress value={progress} className="w-full" />
                        <p className="text-sm text-gray-600 mt-2">{progress}% complete</p>
                      </div>
                    </div>
                  )}

                  {progress === 100 && (
                    <div className="space-y-4">
                      <div className="bg-green-50 border border-green-200 rounded-lg p-4">
                        <h3 className="font-semibold text-green-800 mb-2">🎉 Your viral clip is ready!</h3>
                        <p className="text-sm text-green-700">
                          Your video has been generated successfully. Preview it below and download when ready.
                        </p>
                      </div>

                      {/* Video Preview */}
                      <div className="bg-black rounded-lg aspect-[9/16] max-w-xs mx-auto relative">
                        <Image
                          src="/placeholder.svg?height=600&width=338"
                          alt="Generated video preview"
                          width={338}
                          height={600}
                          className="rounded-lg object-cover"
                        />
                        <Button
                          size="sm"
                          className="absolute top-1/2 left-1/2 transform -translate-x-1/2 -translate-y-1/2 bg-white/20 backdrop-blur-sm hover:bg-white/30"
                        >
                          <Play className="w-4 h-4" />
                        </Button>
                      </div>

                      <div className="flex space-x-4">
                        <Button className="flex-1 bg-transparent" variant="outline">
                          <Download className="w-4 h-4 mr-2" />
                          Download HD
                        </Button>
                        <Button className="flex-1">
                          <Share className="w-4 h-4 mr-2" />
                          Share
                        </Button>
                      </div>
                    </div>
                  )}
                </div>
              </CardContent>
            </Card>
          </div>
        </div>
      </div>
    </div>
  )
}
