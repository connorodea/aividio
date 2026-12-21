import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Badge } from "@/components/ui/badge"
import { Progress } from "@/components/ui/progress"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import {
  Play,
  Plus,
  TrendingUp,
  Eye,
  ThumbsUp,
  MessageSquare,
  Clock,
  Video,
  ImageIcon,
  FileText,
  Settings,
  BarChart3,
} from "lucide-react"
import Image from "next/image"

export default function Dashboard() {
  return (
    <div className="min-h-screen bg-gray-50">
      {/* Header */}
      <header className="bg-white border-b">
        <div className="px-6 py-4 flex items-center justify-between">
          <div className="flex items-center space-x-4">
            <div className="flex items-center space-x-2">
              <div className="w-8 h-8 bg-gradient-to-r from-purple-600 to-blue-600 rounded-lg flex items-center justify-center">
                <Play className="w-4 h-4 text-white" />
              </div>
              <span className="text-xl font-bold bg-gradient-to-r from-purple-600 to-blue-600 bg-clip-text text-transparent">
                AiVidio
              </span>
            </div>
            <Badge variant="secondary">Pro Plan</Badge>
          </div>
          <div className="flex items-center space-x-4">
            <Button size="sm" className="bg-gradient-to-r from-purple-600 to-blue-600">
              <Plus className="w-4 h-4 mr-2" />
              Create Video
            </Button>
            <Button size="sm" variant="outline">
              <Settings className="w-4 h-4" />
            </Button>
          </div>
        </div>
      </header>

      <div className="flex">
        {/* Sidebar */}
        <aside className="w-64 bg-white border-r min-h-screen">
          <nav className="p-4 space-y-2">
            <Button variant="ghost" className="w-full justify-start bg-purple-50 text-purple-700">
              <BarChart3 className="w-4 h-4 mr-2" />
              Dashboard
            </Button>
            <Button variant="ghost" className="w-full justify-start">
              <Video className="w-4 h-4 mr-2" />
              Videos
            </Button>
            <Button variant="ghost" className="w-full justify-start">
              <ImageIcon className="w-4 h-4 mr-2" />
              Thumbnails
            </Button>
            <Button variant="ghost" className="w-full justify-start">
              <FileText className="w-4 h-4 mr-2" />
              Scripts
            </Button>
            <Button variant="ghost" className="w-full justify-start">
              <Clock className="w-4 h-4 mr-2" />
              Scheduler
            </Button>
          </nav>
        </aside>

        {/* Main Content */}
        <main className="flex-1 p-6">
          {/* Stats Cards */}
          <div className="grid grid-cols-1 md:grid-cols-4 gap-6 mb-8">
            <Card>
              <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                <CardTitle className="text-sm font-medium">Total Views</CardTitle>
                <Eye className="h-4 w-4 text-muted-foreground" />
              </CardHeader>
              <CardContent>
                <div className="text-2xl font-bold">1.2M</div>
                <p className="text-xs text-muted-foreground">
                  <span className="text-green-600">+12.5%</span> from last month
                </p>
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                <CardTitle className="text-sm font-medium">Videos Created</CardTitle>
                <Video className="h-4 w-4 text-muted-foreground" />
              </CardHeader>
              <CardContent>
                <div className="text-2xl font-bold">47</div>
                <p className="text-xs text-muted-foreground">
                  <span className="text-green-600">+8</span> this month
                </p>
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                <CardTitle className="text-sm font-medium">Avg. CTR</CardTitle>
                <TrendingUp className="h-4 w-4 text-muted-foreground" />
              </CardHeader>
              <CardContent>
                <div className="text-2xl font-bold">8.4%</div>
                <p className="text-xs text-muted-foreground">
                  <span className="text-green-600">+2.1%</span> improvement
                </p>
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                <CardTitle className="text-sm font-medium">Engagement</CardTitle>
                <ThumbsUp className="h-4 w-4 text-muted-foreground" />
              </CardHeader>
              <CardContent>
                <div className="text-2xl font-bold">94.2%</div>
                <p className="text-xs text-muted-foreground">
                  <span className="text-green-600">+5.3%</span> likes ratio
                </p>
              </CardContent>
            </Card>
          </div>

          {/* Usage Progress */}
          <Card className="mb-8">
            <CardHeader>
              <CardTitle>Monthly Usage</CardTitle>
              <CardDescription>Your current plan usage for this month</CardDescription>
            </CardHeader>
            <CardContent>
              <div className="space-y-4">
                <div>
                  <div className="flex justify-between text-sm mb-2">
                    <span>Videos Generated</span>
                    <span>23 / 50</span>
                  </div>
                  <Progress value={46} className="h-2" />
                </div>
                <div>
                  <div className="flex justify-between text-sm mb-2">
                    <span>AI Credits</span>
                    <span>1,240 / 2,000</span>
                  </div>
                  <Progress value={62} className="h-2" />
                </div>
              </div>
            </CardContent>
          </Card>

          {/* Recent Videos */}
          <Tabs defaultValue="recent" className="space-y-4">
            <TabsList>
              <TabsTrigger value="recent">Recent Videos</TabsTrigger>
              <TabsTrigger value="trending">Top Performing</TabsTrigger>
              <TabsTrigger value="scheduled">Scheduled</TabsTrigger>
            </TabsList>

            <TabsContent value="recent" className="space-y-4">
              <div className="grid gap-4">
                <Card>
                  <CardContent className="p-4">
                    <div className="flex items-center space-x-4">
                      <Image
                        src="/placeholder.svg?height=80&width=120"
                        alt="Video thumbnail"
                        width={120}
                        height={80}
                        className="rounded-lg object-cover"
                      />
                      <div className="flex-1">
                        <h3 className="font-semibold">10 AI Tools That Will Change Your Life in 2024</h3>
                        <p className="text-sm text-gray-600 mb-2">Published 2 days ago</p>
                        <div className="flex items-center space-x-4 text-sm text-gray-500">
                          <span className="flex items-center">
                            <Eye className="w-4 h-4 mr-1" />
                            45.2K views
                          </span>
                          <span className="flex items-center">
                            <ThumbsUp className="w-4 h-4 mr-1" />
                            2.1K likes
                          </span>
                          <span className="flex items-center">
                            <MessageSquare className="w-4 h-4 mr-1" />
                            187 comments
                          </span>
                        </div>
                      </div>
                      <Badge className="bg-green-100 text-green-700">Published</Badge>
                    </div>
                  </CardContent>
                </Card>

                <Card>
                  <CardContent className="p-4">
                    <div className="flex items-center space-x-4">
                      <Image
                        src="/placeholder.svg?height=80&width=120"
                        alt="Video thumbnail"
                        width={120}
                        height={80}
                        className="rounded-lg object-cover"
                      />
                      <div className="flex-1">
                        <h3 className="font-semibold">ChatGPT vs Claude: The Ultimate AI Showdown</h3>
                        <p className="text-sm text-gray-600 mb-2">Published 5 days ago</p>
                        <div className="flex items-center space-x-4 text-sm text-gray-500">
                          <span className="flex items-center">
                            <Eye className="w-4 h-4 mr-1" />
                            78.5K views
                          </span>
                          <span className="flex items-center">
                            <ThumbsUp className="w-4 h-4 mr-1" />
                            3.4K likes
                          </span>
                          <span className="flex items-center">
                            <MessageSquare className="w-4 h-4 mr-1" />
                            298 comments
                          </span>
                        </div>
                      </div>
                      <Badge className="bg-green-100 text-green-700">Published</Badge>
                    </div>
                  </CardContent>
                </Card>

                <Card>
                  <CardContent className="p-4">
                    <div className="flex items-center space-x-4">
                      <Image
                        src="/placeholder.svg?height=80&width=120"
                        alt="Video thumbnail"
                        width={120}
                        height={80}
                        className="rounded-lg object-cover"
                      />
                      <div className="flex-1">
                        <h3 className="font-semibold">How I Automated My Entire Business with AI</h3>
                        <p className="text-sm text-gray-600 mb-2">Scheduled for tomorrow</p>
                        <div className="flex items-center space-x-4 text-sm text-gray-500">
                          <span>Ready to publish</span>
                        </div>
                      </div>
                      <Badge className="bg-blue-100 text-blue-700">Scheduled</Badge>
                    </div>
                  </CardContent>
                </Card>
              </div>
            </TabsContent>
          </Tabs>
        </main>
      </div>
    </div>
  )
}
