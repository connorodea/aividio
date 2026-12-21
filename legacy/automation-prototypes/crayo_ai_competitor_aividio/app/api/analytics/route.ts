import { type NextRequest, NextResponse } from "next/server"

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
  createdAt: string
  performance: "viral" | "good" | "average" | "poor"
}

const mockAnalytics: VideoAnalytics[] = [
  {
    id: "video_1",
    title: "AITA for not sharing lottery winnings?",
    views: 2450000,
    likes: 185000,
    comments: 12400,
    shares: 45600,
    ctr: 12.8,
    avgWatchTime: 42,
    viralScore: 94,
    platform: "TikTok",
    createdAt: "2024-01-20",
    performance: "viral",
  },
  {
    id: "video_2",
    title: "Fake text conversation gone wrong",
    views: 890000,
    likes: 67000,
    comments: 3200,
    shares: 18900,
    ctr: 8.4,
    avgWatchTime: 38,
    viralScore: 78,
    platform: "YouTube Shorts",
    createdAt: "2024-01-18",
    performance: "good",
  },
  {
    id: "video_3",
    title: "Reddit story: Entitled Karen",
    views: 1200000,
    likes: 95000,
    comments: 5600,
    shares: 28000,
    ctr: 9.7,
    avgWatchTime: 45,
    viralScore: 85,
    platform: "Instagram Reels",
    createdAt: "2024-01-15",
    performance: "good",
  },
]

export async function GET(request: NextRequest) {
  const { searchParams } = new URL(request.url)
  const timeframe = searchParams.get("timeframe") || "7d"
  const platform = searchParams.get("platform") || "all"

  let filteredAnalytics = [...mockAnalytics]

  // Filter by platform
  if (platform !== "all") {
    filteredAnalytics = filteredAnalytics.filter((a) => a.platform.toLowerCase() === platform.toLowerCase())
  }

  // Calculate aggregated metrics
  const totalViews = filteredAnalytics.reduce((sum, a) => sum + a.views, 0)
  const totalLikes = filteredAnalytics.reduce((sum, a) => sum + a.likes, 0)
  const totalComments = filteredAnalytics.reduce((sum, a) => sum + a.comments, 0)
  const totalShares = filteredAnalytics.reduce((sum, a) => sum + a.shares, 0)
  const avgCTR = filteredAnalytics.reduce((sum, a) => sum + a.ctr, 0) / filteredAnalytics.length
  const avgViralScore = filteredAnalytics.reduce((sum, a) => sum + a.viralScore, 0) / filteredAnalytics.length

  const summary = {
    totalViews,
    totalLikes,
    totalComments,
    totalShares,
    avgCTR: Math.round(avgCTR * 10) / 10,
    avgViralScore: Math.round(avgViralScore),
    totalVideos: filteredAnalytics.length,
    viralVideos: filteredAnalytics.filter((a) => a.performance === "viral").length,
  }

  return NextResponse.json({
    summary,
    videos: filteredAnalytics,
    timeframe,
    platform,
  })
}
