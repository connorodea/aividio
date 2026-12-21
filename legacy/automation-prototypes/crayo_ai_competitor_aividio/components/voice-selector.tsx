"use client"

import { useState } from "react"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Label } from "@/components/ui/label"
import { Slider } from "@/components/ui/slider"
import { Badge } from "@/components/ui/badge"
import { Play, Pause, Volume2, Mic } from "lucide-react"

interface Voice {
  id: string
  name: string
  gender: string
  age: string
  accent: string
  description: string
  premium: boolean
  language: string
}

const voices: Voice[] = [
  {
    id: "sarah-young",
    name: "Sarah",
    gender: "Female",
    age: "Young",
    accent: "American",
    description: "Energetic and friendly, perfect for lifestyle content",
    premium: false,
    language: "en-US",
  },
  {
    id: "marcus-deep",
    name: "Marcus",
    gender: "Male",
    age: "Adult",
    accent: "American",
    description: "Deep and authoritative, great for storytelling",
    premium: true,
    language: "en-US",
  },
  {
    id: "emma-british",
    name: "Emma",
    gender: "Female",
    age: "Adult",
    accent: "British",
    description: "Sophisticated and clear, ideal for educational content",
    premium: true,
    language: "en-GB",
  },
  {
    id: "alex-casual",
    name: "Alex",
    gender: "Male",
    age: "Young",
    accent: "American",
    description: "Casual and relatable, perfect for gaming content",
    premium: false,
    language: "en-US",
  },
]

interface VoiceSelectorProps {
  onVoiceChange: (voice: any) => void
}

export function VoiceSelector({ onVoiceChange }: VoiceSelectorProps) {
  const [selectedVoice, setSelectedVoice] = useState<Voice | null>(null)
  const [speed, setSpeed] = useState([1.0])
  const [pitch, setPitch] = useState([1.0])
  const [isPlaying, setIsPlaying] = useState(false)
  const [isGenerating, setIsGenerating] = useState(false)

  const handleVoiceSelect = (voiceId: string) => {
    const voice = voices.find((v) => v.id === voiceId)
    if (voice) {
      setSelectedVoice(voice)
      onVoiceChange({
        voice: voice.id,
        speed: speed[0],
        pitch: pitch[0],
        language: voice.language,
      })
    }
  }

  const playPreview = async () => {
    if (!selectedVoice) return

    setIsGenerating(true)
    try {
      const response = await fetch("/api/voices/generate", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          text: "Hey there! This is a preview of how your viral video will sound. Pretty amazing, right?",
          voice: selectedVoice.id,
          language: selectedVoice.language,
          speed: speed[0],
          pitch: pitch[0],
        }),
      })

      if (response.ok) {
        const audioData = await response.json()
        // In a real app, you'd play the audio file
        setIsPlaying(true)
        setTimeout(() => setIsPlaying(false), 3000) // Simulate 3s audio
      }
    } catch (error) {
      console.error("Failed to generate voice preview:", error)
    } finally {
      setIsGenerating(false)
    }
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center">
          <Mic className="w-5 h-5 mr-2 text-blue-600" />
          AI Voice Selection
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-6">
        <div>
          <Label htmlFor="voice-select">Choose Voice</Label>
          <Select onValueChange={handleVoiceSelect}>
            <SelectTrigger className="mt-2">
              <SelectValue placeholder="Select an AI voice" />
            </SelectTrigger>
            <SelectContent>
              {voices.map((voice) => (
                <SelectItem key={voice.id} value={voice.id}>
                  <div className="flex items-center justify-between w-full">
                    <div>
                      <span className="font-medium">{voice.name}</span>
                      <span className="text-sm text-gray-500 ml-2">
                        {voice.gender} • {voice.age} • {voice.accent}
                      </span>
                    </div>
                    {voice.premium && <Badge className="bg-purple-100 text-purple-700 ml-2">Premium</Badge>}
                  </div>
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>

        {selectedVoice && (
          <div className="space-y-4 border-t pt-4">
            <div className="bg-gray-50 rounded-lg p-4">
              <div className="flex items-center justify-between mb-2">
                <h4 className="font-semibold">{selectedVoice.name}</h4>
                <div className="flex items-center space-x-2">
                  {selectedVoice.premium && <Badge className="bg-purple-100 text-purple-700">Premium</Badge>}
                  <Badge variant="outline">{selectedVoice.language}</Badge>
                </div>
              </div>
              <p className="text-sm text-gray-600 mb-3">{selectedVoice.description}</p>

              <Button onClick={playPreview} disabled={isGenerating} size="sm" className="bg-blue-600 hover:bg-blue-700">
                {isGenerating ? (
                  <Volume2 className="w-4 h-4 mr-2 animate-pulse" />
                ) : isPlaying ? (
                  <Pause className="w-4 h-4 mr-2" />
                ) : (
                  <Play className="w-4 h-4 mr-2" />
                )}
                {isGenerating ? "Generating..." : isPlaying ? "Playing..." : "Preview Voice"}
              </Button>
            </div>

            <div className="grid grid-cols-2 gap-4">
              <div>
                <Label>Speed: {speed[0]}x</Label>
                <Slider value={speed} onValueChange={setSpeed} max={2} min={0.5} step={0.1} className="mt-2" />
              </div>
              <div>
                <Label>Pitch: {pitch[0]}x</Label>
                <Slider value={pitch} onValueChange={setPitch} max={1.5} min={0.5} step={0.1} className="mt-2" />
              </div>
            </div>
          </div>
        )}
      </CardContent>
    </Card>
  )
}
