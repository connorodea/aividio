"use client"

import { useState } from "react"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Textarea } from "@/components/ui/textarea"
import { Badge } from "@/components/ui/badge"
import { Loader2, ExternalLink, TrendingUp, MessageSquare, Clock } from "lucide-react"

interface RedditPost {
  title: string
  story: string
  metadata: {
    author: string
    subreddit: string
    score: number
    comments: number
  }
  estimatedDuration: number
  wordCount: number
}

interface RedditFetcherProps {
  onContentFetched: (content: RedditPost) => void
}

export function RedditFetcher({ onContentFetched }: RedditFetcherProps) {
  const [url, setUrl] = useState("")
  const [isLoading, setIsLoading] = useState(false)
  const [fetchedPost, setFetchedPost] = useState<RedditPost | null>(null)
  const [error, setError] = useState("")

  const fetchRedditPost = async () => {
    if (!url.includes("reddit.com")) {
      setError("Please enter a valid Reddit URL")
      return
    }

    setIsLoading(true)
    setError("")

    try {
      const response = await fetch("/api/reddit/fetch", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ url }),
      })

      if (!response.ok) {
        throw new Error("Failed to fetch Reddit post")
      }

      const post = await response.json()
      setFetchedPost(post)
      onContentFetched(post)
    } catch (err) {
      setError("Failed to fetch Reddit post. Please check the URL and try again.")
    } finally {
      setIsLoading(false)
    }
  }

  const formatTimeAgo = (timestamp: number) => {
    const now = Date.now() / 1000
    const diff = now - timestamp
    const hours = Math.floor(diff / 3600)
    return `${hours}h ago`
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center">
          <ExternalLink className="w-5 h-5 mr-2 text-orange-600" />
          Reddit Story Fetcher
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-4">
        <div>
          <Label htmlFor="reddit-url">Reddit Post URL</Label>
          <div className="flex space-x-2 mt-2">
            <Input
              id="reddit-url"
              placeholder="https://reddit.com/r/AmItheAsshole/comments/..."
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              className="flex-1"
            />
            <Button
              onClick={fetchRedditPost}
              disabled={isLoading || !url}
              className="bg-orange-600 hover:bg-orange-700"
            >
              {isLoading ? <Loader2 className="w-4 h-4 animate-spin" /> : "Fetch"}
            </Button>
          </div>
          {error && <p className="text-sm text-red-600 mt-2">{error}</p>}
        </div>

        {fetchedPost && (
          <div className="space-y-4 border-t pt-4">
            <div className="flex items-start justify-between">
              <div className="flex-1">
                <h3 className="font-semibold text-lg mb-2">{fetchedPost.title}</h3>
                <div className="flex items-center space-x-4 text-sm text-gray-600 mb-3">
                  <span className="flex items-center">
                    <TrendingUp className="w-4 h-4 mr-1" />
                    {fetchedPost.metadata.score} upvotes
                  </span>
                  <span className="flex items-center">
                    <MessageSquare className="w-4 h-4 mr-1" />
                    {fetchedPost.metadata.comments} comments
                  </span>
                  <span className="flex items-center">
                    <Clock className="w-4 h-4 mr-1" />~{fetchedPost.estimatedDuration}s video
                  </span>
                </div>
                <div className="flex items-center space-x-2 mb-3">
                  <Badge className="bg-orange-100 text-orange-700">r/{fetchedPost.metadata.subreddit}</Badge>
                  <Badge variant="outline">u/{fetchedPost.metadata.author}</Badge>
                  <Badge variant="outline">{fetchedPost.wordCount} words</Badge>
                </div>
              </div>
            </div>

            <div>
              <Label htmlFor="story-preview">Story Preview</Label>
              <Textarea
                id="story-preview"
                value={fetchedPost.story}
                readOnly
                className="min-h-[200px] mt-2 bg-gray-50"
              />
            </div>

            <div className="bg-blue-50 border border-blue-200 rounded-lg p-4">
              <h4 className="font-semibold text-blue-800 mb-2">✨ Ready for Video Generation</h4>
              <p className="text-sm text-blue-700">
                This story has been optimized for viral video creation. The content will be automatically formatted with
                engaging pacing and dramatic pauses.
              </p>
            </div>
          </div>
        )}
      </CardContent>
    </Card>
  )
}
