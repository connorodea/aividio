"use client"

import { useState, useEffect } from "react"
import { Button } from "@/components/ui/button"
import { Card, CardContent } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Badge } from "@/components/ui/badge"
import { Star, Download, Search, Crown, Play } from "lucide-react"
import Image from "next/image"

interface Template {
  id: string
  name: string
  description: string
  category: string
  thumbnail: string
  author: string
  downloads: number
  rating: number
  price: number
  isPremium: boolean
  tags: string[]
}

export function TemplateMarketplace() {
  const [templates, setTemplates] = useState<Template[]>([])
  const [loading, setLoading] = useState(true)
  const [search, setSearch] = useState("")
  const [category, setCategory] = useState("all")
  const [sort, setSort] = useState("popular")

  useEffect(() => {
    fetchTemplates()
  }, [category, search, sort])

  const fetchTemplates = async () => {
    setLoading(true)
    try {
      const params = new URLSearchParams({
        ...(category !== "all" && { category }),
        ...(search && { search }),
        sort,
      })

      const response = await fetch(`/api/templates?${params}`)
      const data = await response.json()
      setTemplates(data.templates)
    } catch (error) {
      console.error("Failed to fetch templates:", error)
    } finally {
      setLoading(false)
    }
  }

  const formatNumber = (num: number) => {
    if (num >= 1000000) return `${(num / 1000000).toFixed(1)}M`
    if (num >= 1000) return `${(num / 1000).toFixed(1)}K`
    return num.toString()
  }

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div>
          <h2 className="text-2xl font-bold">Template Marketplace</h2>
          <p className="text-gray-600">500+ viral templates created by top creators</p>
        </div>
        <Button className="bg-purple-600 hover:bg-purple-700">
          <Crown className="w-4 h-4 mr-2" />
          Create Template
        </Button>
      </div>

      {/* Filters */}
      <div className="flex flex-col sm:flex-row gap-4">
        <div className="relative flex-1">
          <Search className="absolute left-3 top-3 h-4 w-4 text-gray-400" />
          <Input
            placeholder="Search templates..."
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            className="pl-10"
          />
        </div>
        <Select value={category} onValueChange={setCategory}>
          <SelectTrigger className="w-48">
            <SelectValue placeholder="Category" />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="all">All Categories</SelectItem>
            <SelectItem value="text conversations">Text Conversations</SelectItem>
            <SelectItem value="reddit stories">Reddit Stories</SelectItem>
            <SelectItem value="trending">Trending</SelectItem>
            <SelectItem value="educational">Educational</SelectItem>
            <SelectItem value="gaming">Gaming</SelectItem>
          </SelectContent>
        </Select>
        <Select value={sort} onValueChange={setSort}>
          <SelectTrigger className="w-40">
            <SelectValue placeholder="Sort by" />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="popular">Most Popular</SelectItem>
            <SelectItem value="rating">Highest Rated</SelectItem>
            <SelectItem value="newest">Newest</SelectItem>
            <SelectItem value="price-low">Price: Low to High</SelectItem>
          </SelectContent>
        </Select>
      </div>

      {/* Templates Grid */}
      <div className="grid md:grid-cols-2 lg:grid-cols-3 gap-6">
        {loading
          ? Array.from({ length: 6 }).map((_, i) => (
              <Card key={i} className="animate-pulse">
                <div className="aspect-video bg-gray-200 rounded-t-lg" />
                <CardContent className="p-4">
                  <div className="h-4 bg-gray-200 rounded mb-2" />
                  <div className="h-3 bg-gray-200 rounded w-2/3" />
                </CardContent>
              </Card>
            ))
          : templates.map((template) => (
              <Card key={template.id} className="group hover:shadow-lg transition-shadow cursor-pointer">
                <div className="relative aspect-video overflow-hidden rounded-t-lg">
                  <Image
                    src={template.thumbnail || "/placeholder.svg"}
                    alt={template.name}
                    fill
                    className="object-cover group-hover:scale-105 transition-transform"
                  />
                  <div className="absolute inset-0 bg-black/0 group-hover:bg-black/20 transition-colors flex items-center justify-center">
                    <Button
                      size="sm"
                      className="opacity-0 group-hover:opacity-100 transition-opacity bg-white/20 backdrop-blur-sm hover:bg-white/30"
                    >
                      <Play className="w-4 h-4" />
                    </Button>
                  </div>
                  {template.isPremium && (
                    <Badge className="absolute top-2 right-2 bg-purple-600">
                      <Crown className="w-3 h-3 mr-1" />
                      Premium
                    </Badge>
                  )}
                </div>

                <CardContent className="p-4">
                  <div className="flex items-start justify-between mb-2">
                    <h3 className="font-semibold text-sm line-clamp-1">{template.name}</h3>
                    <div className="flex items-center text-xs text-gray-600">
                      <Star className="w-3 h-3 fill-yellow-400 text-yellow-400 mr-1" />
                      {template.rating}
                    </div>
                  </div>

                  <p className="text-xs text-gray-600 mb-3 line-clamp-2">{template.description}</p>

                  <div className="flex items-center justify-between mb-3">
                    <span className="text-xs text-gray-500">by {template.author}</span>
                    <div className="flex items-center text-xs text-gray-500">
                      <Download className="w-3 h-3 mr-1" />
                      {formatNumber(template.downloads)}
                    </div>
                  </div>

                  <div className="flex flex-wrap gap-1 mb-3">
                    {template.tags.slice(0, 3).map((tag) => (
                      <Badge key={tag} variant="outline" className="text-xs">
                        {tag}
                      </Badge>
                    ))}
                  </div>

                  <div className="flex items-center justify-between">
                    <span className="font-semibold">{template.price === 0 ? "Free" : `$${template.price}`}</span>
                    <Button size="sm" className="bg-purple-600 hover:bg-purple-700">
                      {template.price === 0 ? "Use Template" : "Purchase"}
                    </Button>
                  </div>
                </CardContent>
              </Card>
            ))}
      </div>
    </div>
  )
}
