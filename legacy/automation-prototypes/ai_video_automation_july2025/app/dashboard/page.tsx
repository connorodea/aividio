"use client"

import { useState } from "react"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { Badge } from "@/components/ui/badge"
import { Plus, Play, FileText, Video, Mic, Settings, Download, Share2, Edit3 } from "lucide-react"
import Link from "next/link"

export default function DashboardPage() {
  const [projects] = useState([
    {
      id: 1,
      title: "Product Demo Video",
      description: "AI-generated product demonstration",
      duration: "2:34",
      status: "completed",
      thumbnail: "/placeholder.svg?height=120&width=200",
      createdAt: "2 hours ago",
    },
    {
      id: 2,
      title: "Marketing Campaign",
      description: "Social media promotional content",
      duration: "1:45",
      status: "processing",
      thumbnail: "/placeholder.svg?height=120&width=200",
      createdAt: "1 day ago",
    },
    {
      id: 3,
      title: "Tutorial Series Ep. 1",
      description: "Educational content for beginners",
      duration: "5:12",
      status: "draft",
      thumbnail: "/placeholder.svg?height=120&width=200",
      createdAt: "3 days ago",
    },
  ])

  return (
    <div className="min-h-screen bg-gray-50">
      {/* Header */}
      <header className="bg-white border-b">
        <div className="container mx-auto px-4 py-4 flex items-center justify-between">
          <div className="flex items-center space-x-2">
            <div className="w-8 h-8 bg-gradient-to-r from-purple-600 to-blue-600 rounded-lg flex items-center justify-center">
              <Play className="w-4 h-4 text-white" />
            </div>
            <span className="text-xl font-bold bg-gradient-to-r from-purple-600 to-blue-600 bg-clip-text text-transparent">
              VideoAI Pro
            </span>
          </div>
          <div className="flex items-center space-x-4">
            <Button variant="outline" size="sm">
              <Settings className="w-4 h-4 mr-2" />
              Settings
            </Button>
            <div className="w-8 h-8 bg-purple-600 rounded-full flex items-center justify-center text-white text-sm font-medium">
              U
            </div>
          </div>
        </div>
      </header>

      <div className="container mx-auto px-4 py-8">
        {/* Welcome Section */}
        <div className="mb-8">
          <h1 className="text-3xl font-bold mb-2">Welcome back!</h1>
          <p className="text-gray-600">Create amazing videos with AI in just a few clicks</p>
        </div>

        {/* Quick Actions */}
        <div className="grid md:grid-cols-4 gap-4 mb-8">
          <Card className="cursor-pointer hover:shadow-lg transition-shadow border-dashed border-2 border-purple-200 bg-purple-50/50">
            <CardContent className="p-6 text-center">
              <div className="w-12 h-12 bg-purple-100 rounded-lg flex items-center justify-center mx-auto mb-4">
                <Plus className="w-6 h-6 text-purple-600" />
              </div>
              <h3 className="font-semibold mb-2">New Project</h3>
              <p className="text-sm text-gray-600">Start from scratch</p>
            </CardContent>
          </Card>

          <Link href="/create">
            <Card className="cursor-pointer hover:shadow-lg transition-shadow">
              <CardContent className="p-6 text-center">
                <div className="w-12 h-12 bg-blue-100 rounded-lg flex items-center justify-center mx-auto mb-4">
                  <FileText className="w-6 h-6 text-blue-600" />
                </div>
                <h3 className="font-semibold mb-2">Text to Video</h3>
                <p className="text-sm text-gray-600">Convert text to video</p>
              </CardContent>
            </Card>
          </Link>

          <Card className="cursor-pointer hover:shadow-lg transition-shadow">
            <CardContent className="p-6 text-center">
              <div className="w-12 h-12 bg-green-100 rounded-lg flex items-center justify-center mx-auto mb-4">
                <Mic className="w-6 h-6 text-green-600" />
              </div>
              <h3 className="font-semibold mb-2">Voice Clone</h3>
              <p className="text-sm text-gray-600">Clone your voice</p>
            </CardContent>
          </Card>

          <Card className="cursor-pointer hover:shadow-lg transition-shadow">
            <CardContent className="p-6 text-center">
              <div className="w-12 h-12 bg-orange-100 rounded-lg flex items-center justify-center mx-auto mb-4">
                <Video className="w-6 h-6 text-orange-600" />
              </div>
              <h3 className="font-semibold mb-2">Templates</h3>
              <p className="text-sm text-gray-600">Use pre-made templates</p>
            </CardContent>
          </Card>
        </div>

        {/* Main Content */}
        <Tabs defaultValue="projects" className="space-y-6">
          <TabsList>
            <TabsTrigger value="projects">My Projects</TabsTrigger>
            <TabsTrigger value="templates">Templates</TabsTrigger>
            <TabsTrigger value="analytics">Analytics</TabsTrigger>
          </TabsList>

          <TabsContent value="projects" className="space-y-6">
            <div className="flex items-center justify-between">
              <h2 className="text-2xl font-bold">Recent Projects</h2>
              <Button>
                <Plus className="w-4 h-4 mr-2" />
                New Project
              </Button>
            </div>

            <div className="grid md:grid-cols-2 lg:grid-cols-3 gap-6">
              {projects.map((project) => (
                <Card key={project.id} className="overflow-hidden hover:shadow-lg transition-shadow">
                  <div className="relative">
                    <img
                      src={project.thumbnail || "/placeholder.svg"}
                      alt={project.title}
                      className="w-full h-32 object-cover"
                    />
                    <div className="absolute inset-0 bg-black/20 flex items-center justify-center opacity-0 hover:opacity-100 transition-opacity">
                      <Button size="sm" className="bg-white/90 text-black hover:bg-white">
                        <Play className="w-4 h-4 mr-2" />
                        Preview
                      </Button>
                    </div>
                    <Badge
                      className={`absolute top-2 right-2 ${
                        project.status === "completed"
                          ? "bg-green-500"
                          : project.status === "processing"
                            ? "bg-yellow-500"
                            : "bg-gray-500"
                      }`}
                    >
                      {project.status}
                    </Badge>
                  </div>
                  <CardHeader className="pb-2">
                    <CardTitle className="text-lg">{project.title}</CardTitle>
                    <CardDescription>{project.description}</CardDescription>
                  </CardHeader>
                  <CardContent className="pt-0">
                    <div className="flex items-center justify-between text-sm text-gray-500 mb-4">
                      <span>{project.duration}</span>
                      <span>{project.createdAt}</span>
                    </div>
                    <div className="flex space-x-2">
                      <Button size="sm" variant="outline" className="flex-1 bg-transparent">
                        <Edit3 className="w-4 h-4 mr-2" />
                        Edit
                      </Button>
                      <Button size="sm" variant="outline">
                        <Download className="w-4 h-4" />
                      </Button>
                      <Button size="sm" variant="outline">
                        <Share2 className="w-4 h-4" />
                      </Button>
                    </div>
                  </CardContent>
                </Card>
              ))}
            </div>
          </TabsContent>

          <TabsContent value="templates">
            <div className="text-center py-12">
              <h3 className="text-xl font-semibold mb-4">Template Library Coming Soon</h3>
              <p className="text-gray-600 mb-6">Choose from hundreds of professionally designed templates</p>
              <Button>Browse Templates</Button>
            </div>
          </TabsContent>

          <TabsContent value="analytics">
            <div className="text-center py-12">
              <h3 className="text-xl font-semibold mb-4">Analytics Dashboard</h3>
              <p className="text-gray-600 mb-6">Track your video performance and engagement metrics</p>
              <Button>View Analytics</Button>
            </div>
          </TabsContent>
        </Tabs>
      </div>
    </div>
  )
}
