"use client"

import { useState, useEffect } from "react"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Badge } from "@/components/ui/badge"
import { Progress } from "@/components/ui/progress"
import { Eye, Heart, MessageSquare, Share, Target, Trophy, BarChart3 } from "lucide-react"

interface AnalyticsSummary {
  totalViews: number
  totalLikes: number
  totalComments: number
  totalShares: number
  avgCTR: number
  avgViralScore: number
  totalVideos: number
  viralVideos: number
}

interface VideoAnalytics {
  id: string
  title: string
  views: number
  likes: number
  comments: number
  shares: number
  ctr: number
  avgWatchTime: number
  viralScore: number
  platform: string
  performance: "viral" | "good" | "average" | "poor"
}

export function AnalyticsDashboard() {
  const [summary, setSummary] = useState<AnalyticsSummary | null>(null)
  const [videos, setVideos] = useState<VideoAnalytics[]>([])
  const [timeframe, setTimeframe] = useState("7d")
  const [platform, setPlatform] = useState("all")
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    fetchAnalytics()
  }, [timeframe, platform])

  const fetchAnalytics = async () => {
    setLoading(true)
    try {
      const params = new URLSearchParams({ timeframe, platform })
      const response = await fetch(`/api/analytics?${params}`)
      const data = await response.json()
      setSummary(data.summary)
      setVideos(data.videos)
    } catch (error) {
      console.error("Failed to fetch analytics:", error)
    } finally {
      setLoading(false)
    }
  }

  const formatNumber = (num: number) => {
    if (num >= 1000000) return `${(num / 1000000).toFixed(1)}M`
    if (num >= 1000) return `${(num / 1000).toFixed(1)}K`
    return num.toString()
  }

  const getPerformanceBadge = (performance: string) => {
    switch (performance) {
      case "viral":
        return <Badge className="bg-purple-100 text-purple-700">🔥 Viral</Badge>
      case "good":
        return <Badge className="bg-green-100 text-green-700">✅ Good</Badge>
      case "average":
        return <Badge className="bg-yellow-100 text-yellow-700">📊 Average</Badge>
      default:
        return <Badge className="bg-gray-100 text-gray-700">📉 Poor</Badge>
    }
  }

  if (loading) {
    return (
      <div className="space-y-6">
        {Array.from({ length: 4 }).map((_, i) => (
          <Card key={i} className="animate-pulse">
            <CardContent className="p-6">
              <div className="h-4 bg-gray-200 rounded mb-4" />
              <div className="h-8 bg-gray-200 rounded" />
            </CardContent>
          </Card>
        ))}
      </div>
    )
  }

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div>
          <h2 className="text-2xl font-bold">Analytics Dashboard</h2>
          <p className="text-gray-600">Track your viral video performance</p>
        </div>
        <div className="flex space-x-4">
          <Select value={timeframe} onValueChange={setTimeframe}>
            <SelectTrigger className="w-32">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="24h">Last 24h</SelectItem>
              <SelectItem value="7d">Last 7 days</SelectItem>
              <SelectItem value="30d">Last 30 days</SelectItem>
              <SelectItem value="90d">Last 90 days</SelectItem>
            </SelectContent>
          </Select>
          <Select value={platform} onValueChange={setPlatform}>
            <SelectTrigger className="w-40">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="all">All Platforms</SelectItem>
              <SelectItem value="tiktok">TikTok</SelectItem>
              <SelectItem value="youtube shorts">YouTube Shorts</SelectItem>
              <SelectItem value="instagram reels">Instagram Reels</SelectItem>
            </SelectContent>
          </Select>
        </div>
      </div>

      {/* Summary Cards */}
      {summary && (
        <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
          <Card>
            <CardContent className="p-4">
              <div className="flex items-center justify-between">
                <div>
                  <p className="text-sm text-gray-600">Total Views</p>
                  <p className="text-2xl font-bold">{formatNumber(summary.totalViews)}</p>
                </div>
                <Eye className="w-8 h-8 text-blue-500" />
              </div>
            </CardContent>
          </Card>

          <Card>
            <CardContent className="p-4">
              <div className="flex items-center justify-between">
                <div>
                  <p className="text-sm text-gray-600">Total Likes</p>
                  <p className="text-2xl font-bold">{formatNumber(summary.totalLikes)}</p>
                </div>
                <Heart className="w-8 h-8 text-red-500" />
              </div>
            </CardContent>
          </Card>

          <Card>
            <CardContent className="p-4">
              <div className="flex items-center justify-between">
                <div>
                  <p className="text-sm text-gray-600">Avg CTR</p>
                  <p className="text-2xl font-bold">{summary.avgCTR}%</p>
                </div>
                <Target className="w-8 h-8 text-green-500" />
              </div>
            </CardContent>
          </Card>

          <Card>
            <CardContent className="p-4">
              <div className="flex items-center justify-between">
                <div>
                  <p className="text-sm text-gray-600">Viral Score</p>
                  <p className="text-2xl font-bold">{summary.avgViralScore}</p>
                </div>
                <Trophy className="w-8 h-8 text-purple-500" />
              </div>
            </CardContent>
          </Card>
        </div>
      )}

      {/* Video Performance */}
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center">
            <BarChart3 className="w-5 h-5 mr-2" />
            Video Performance
          </CardTitle>
        </CardHeader>
        <CardContent>
          <div className="space-y-4">
            {videos.map((video) => (
              <div key={video.id} className="border rounded-lg p-4">
                <div className="flex items-start justify-between mb-3">
                  <div className="flex-1">
                    <h3 className="font-semibold mb-1">{video.title}</h3>
                    <div className="flex items-center space-x-4 text-sm text-gray-600">
                      <span className="flex items-center">
                        <Eye className="w-4 h-4 mr-1" />
                        {formatNumber(video.views)}
                      </span>
                      <span className="flex items-center">
                        <Heart className="w-4 h-4 mr-1" />
                        {formatNumber(video.likes)}
                      </span>
                      <span className="flex items-center">
                        <MessageSquare className="w-4 h-4 mr-1" />
                        {formatNumber(video.comments)}
                      </span>
                      <span className="flex items-center">
                        <Share className="w-4 h-4 mr-1" />
                        {formatNumber(video.shares)}
                      </span>
                    </div>
                  </div>
                  <div className="flex items-center space-x-2">
                    {getPerformanceBadge(video.performance)}
                    <Badge variant="outline">{video.platform}</Badge>
                  </div>
                </div>

                <div className="grid grid-cols-3 gap-4 text-sm">
                  <div>
                    <span className="text-gray-600">CTR:</span>
                    <div className="flex items-center mt-1">
                      <Progress value={video.ctr} max={20} className="flex-1 h-2 mr-2" />
                      <span className="font-medium">{video.ctr}%</span>
                    </div>
                  </div>
                  <div>
                    <span className="text-gray-600">Watch Time:</span>
                    <div className="flex items-center mt-1">
                      <Progress value={video.avgWatchTime} max={60} className="flex-1 h-2 mr-2" />
                      <span className="font-medium">{video.avgWatchTime}s</span>
                    </div>
                  </div>
                  <div>
                    <span className="text-gray-600">Viral Score:</span>
                    <div className="flex items-center mt-1">
                      <Progress value={video.viralScore} className="flex-1 h-2 mr-2" />
                      <span className="font-medium">{video.viralScore}/100</span>
                    </div>
                  </div>
                </div>
              </div>
            ))}
          </div>
        </CardContent>
      </Card>
    </div>
  )
}
