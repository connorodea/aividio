import { NextResponse } from "next/server"

// Mock voice data - in production, this would come from ElevenLabs API
const voices = [
  {
    id: "sarah_professional",
    name: "Sarah",
    accent: "American",
    gender: "Female",
    age: "Adult",
    description: "Professional and clear, perfect for business content",
    category: "Professional",
    preview_url: "/api/voices/sarah_professional/preview",
    languages: ["en-US", "en-CA"],
    emotions: ["neutral", "confident", "friendly"],
  },
  {
    id: "james_british",
    name: "James",
    accent: "British",
    gender: "Male",
    age: "Adult",
    description: "Authoritative and warm, great for educational content",
    category: "Educational",
    preview_url: "/api/voices/james_british/preview",
    languages: ["en-GB", "en-AU"],
    emotions: ["neutral", "authoritative", "warm"],
  },
  {
    id: "maria_spanish",
    name: "Maria",
    accent: "Spanish",
    gender: "Female",
    age: "Adult",
    description: "Friendly and energetic, ideal for marketing content",
    category: "Marketing",
    preview_url: "/api/voices/maria_spanish/preview",
    languages: ["es-ES", "es-MX", "en-US"],
    emotions: ["friendly", "energetic", "enthusiastic"],
  },
  {
    id: "david_australian",
    name: "David",
    accent: "Australian",
    gender: "Male",
    age: "Adult",
    description: "Casual and approachable, perfect for lifestyle content",
    category: "Lifestyle",
    preview_url: "/api/voices/david_australian/preview",
    languages: ["en-AU", "en-US"],
    emotions: ["casual", "friendly", "relaxed"],
  },
  {
    id: "yuki_japanese",
    name: "Yuki",
    accent: "Japanese",
    gender: "Female",
    age: "Adult",
    description: "Gentle and precise, excellent for technical content",
    category: "Technical",
    preview_url: "/api/voices/yuki_japanese/preview",
    languages: ["ja-JP", "en-US"],
    emotions: ["gentle", "precise", "calm"],
  },
  {
    id: "pierre_french",
    name: "Pierre",
    accent: "French",
    gender: "Male",
    age: "Adult",
    description: "Sophisticated and smooth, great for luxury brands",
    category: "Luxury",
    preview_url: "/api/voices/pierre_french/preview",
    languages: ["fr-FR", "en-US", "en-GB"],
    emotions: ["sophisticated", "smooth", "elegant"],
  },
  {
    id: "alex_neutral",
    name: "Alex",
    accent: "Neutral",
    gender: "Non-binary",
    age: "Adult",
    description: "Versatile and clear, suitable for any content type",
    category: "Versatile",
    preview_url: "/api/voices/alex_neutral/preview",
    languages: ["en-US", "en-GB", "en-CA"],
    emotions: ["neutral", "friendly", "professional"],
  },
  {
    id: "elena_italian",
    name: "Elena",
    accent: "Italian",
    gender: "Female",
    age: "Adult",
    description: "Expressive and melodic, perfect for creative content",
    category: "Creative",
    preview_url: "/api/voices/elena_italian/preview",
    languages: ["it-IT", "en-US"],
    emotions: ["expressive", "melodic", "passionate"],
  },
]

export async function GET() {
  try {
    return NextResponse.json({
      voices,
      total: voices.length,
      categories: [
        "Professional",
        "Educational",
        "Marketing",
        "Lifestyle",
        "Technical",
        "Luxury",
        "Versatile",
        "Creative",
      ],
    })
  } catch (error) {
    console.error("Error fetching voices:", error)
    return NextResponse.json({ error: "Failed to fetch voices" }, { status: 500 })
  }
}
