import { type NextRequest, NextResponse } from "next/server"

interface RedditPost {
  title: string
  selftext: string
  author: string
  score: number
  num_comments: number
  created_utc: number
  subreddit: string
}

export async function POST(request: NextRequest) {
  try {
    const { url } = await request.json()

    // Extract Reddit post ID from URL
    const postIdMatch = url.match(/\/comments\/([a-zA-Z0-9]+)\//)
    if (!postIdMatch) {
      return NextResponse.json({ error: "Invalid Reddit URL" }, { status: 400 })
    }

    const postId = postIdMatch[1]

    // Simulate Reddit API call (in production, use Reddit API)
    const mockRedditData: RedditPost = {
      title: "AITA for not sharing my lottery winnings with my family?",
      selftext: `So I (28M) recently won $50,000 in the lottery. Not life-changing money, but definitely significant for me. I've been struggling financially for years, working two jobs just to make ends meet.

When I told my family about the win, they immediately started suggesting how I should spend it. My mom thinks I should help pay for my sister's wedding ($15k), my dad wants me to contribute to the family vacation fund ($5k), and my brother asked for help with his car payments.

The thing is, I have $30k in student loans and credit card debt. I was planning to use most of the money to pay that off and maybe put some in savings for the first time in my life.

My family is calling me selfish and saying that family should come first. They're saying I'm being greedy and that I should share my good fortune.

AITA for wanting to use MY lottery winnings to improve MY financial situation instead of helping everyone else?`,
      author: "ThrowawayLotto123",
      score: 2847,
      num_comments: 1203,
      created_utc: Date.now() / 1000 - 3600,
      subreddit: "AmItheAsshole",
    }

    // Process the content for video generation
    const processedContent = {
      title: mockRedditData.title,
      story: mockRedditData.selftext,
      metadata: {
        author: mockRedditData.author,
        subreddit: mockRedditData.subreddit,
        score: mockRedditData.score,
        comments: mockRedditData.num_comments,
      },
      estimatedDuration: Math.ceil(mockRedditData.selftext.length / 150), // ~150 chars per second
      wordCount: mockRedditData.selftext.split(" ").length,
    }

    return NextResponse.json(processedContent)
  } catch (error) {
    return NextResponse.json({ error: "Failed to fetch Reddit post" }, { status: 500 })
  }
}
