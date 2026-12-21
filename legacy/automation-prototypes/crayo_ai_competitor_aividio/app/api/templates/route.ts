import { type NextRequest, NextResponse } from "next/server"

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
  config: {
    aspectRatio: string
    duration: string
    style: string
    effects: string[]
  }
  createdAt: string
}

const templates: Template[] = [
  {
    id: "viral-text-neon",
    name: "Neon Text Conversations",
    description: "Cyberpunk-style text conversations with neon effects and glitch transitions",
    category: "Text Conversations",
    thumbnail: "/templates/neon-text.jpg",
    author: "ViralCreator",
    downloads: 15420,
    rating: 4.9,
    price: 0,
    isPremium: false,
    tags: ["neon", "cyberpunk", "text", "viral", "trending"],
    config: {
      aspectRatio: "9:16",
      duration: "30-60s",
      style: "neon",
      effects: ["glitch", "neon-glow", "typing-animation"],
    },
    createdAt: "2024-01-15",
  },
  {
    id: "reddit-gaming-split",
    name: "Gaming Split Screen Pro",
    description: "Professional Reddit story template with Minecraft parkour background",
    category: "Reddit Stories",
    thumbnail: "/templates/gaming-split.jpg",
    author: "ProEditor",
    downloads: 8930,
    rating: 4.8,
    price: 5,
    isPremium: true,
    tags: ["reddit", "gaming", "minecraft", "split-screen", "professional"],
    config: {
      aspectRatio: "9:16",
      duration: "60-120s",
      style: "gaming",
      effects: ["split-screen", "smooth-transitions", "dynamic-text"],
    },
    createdAt: "2024-01-10",
  },
  {
    id: "tiktok-trending-2024",
    name: "TikTok Trending Format",
    description: "Latest TikTok viral format with trending effects and transitions",
    category: "Trending",
    thumbnail: "/templates/tiktok-trending.jpg",
    author: "TrendMaster",
    downloads: 23150,
    rating: 4.95,
    price: 3,
    isPremium: true,
    tags: ["tiktok", "trending", "viral", "2024", "effects"],
    config: {
      aspectRatio: "9:16",
      duration: "15-30s",
      style: "trending",
      effects: ["zoom-transitions", "text-animations", "trending-sounds"],
    },
    createdAt: "2024-01-20",
  },
]

export async function GET(request: NextRequest) {
  const { searchParams } = new URL(request.url)
  const category = searchParams.get("category")
  const search = searchParams.get("search")
  const sort = searchParams.get("sort") || "popular"

  let filteredTemplates = [...templates]

  // Filter by category
  if (category && category !== "all") {
    filteredTemplates = filteredTemplates.filter((t) => t.category.toLowerCase() === category.toLowerCase())
  }

  // Filter by search
  if (search) {
    const searchLower = search.toLowerCase()
    filteredTemplates = filteredTemplates.filter(
      (t) =>
        t.name.toLowerCase().includes(searchLower) ||
        t.description.toLowerCase().includes(searchLower) ||
        t.tags.some((tag) => tag.toLowerCase().includes(searchLower)),
    )
  }

  // Sort templates
  switch (sort) {
    case "popular":
      filteredTemplates.sort((a, b) => b.downloads - a.downloads)
      break
    case "rating":
      filteredTemplates.sort((a, b) => b.rating - a.rating)
      break
    case "newest":
      filteredTemplates.sort((a, b) => new Date(b.createdAt).getTime() - new Date(a.createdAt).getTime())
      break
    case "price-low":
      filteredTemplates.sort((a, b) => a.price - b.price)
      break
  }

  return NextResponse.json({
    templates: filteredTemplates,
    total: filteredTemplates.length,
    categories: ["Text Conversations", "Reddit Stories", "Trending", "Educational", "Gaming"],
  })
}
