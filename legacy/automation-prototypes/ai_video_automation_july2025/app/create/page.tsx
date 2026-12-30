"use client"

import { useState } from "react"
import { ScriptEditor } from "@/components/script-editor"
import { VoiceSettings } from "@/components/voice-settings"
import { VisualSettings } from "@/components/visual-settings"
import { AudioSettings } from "@/components/audio-settings"
import { OutputSettings } from "@/components/output-settings"
import { VideoGenerator } from "@/components/video-generator"

const CreatePage = () => {
  const [script, setScript] = useState("")
  const [voiceSettings, setVoiceSettings] = useState({})
  const [visualSettings, setVisualSettings] = useState({})
  const [audioSettings, setAudioSettings] = useState({})
  const [outputSettings, setOutputSettings] = useState({})
  const [videoPreview, setVideoPreview] = useState(false)

  return (
    <div className="container mx-auto p-4">
      <h1 className="text-2xl font-bold mb-4">Create Video</h1>
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        <div>
          <ScriptEditor setScript={setScript} />
          <VoiceSettings setVoiceSettings={setVoiceSettings} />
          <VisualSettings setVisualSettings={setVisualSettings} />
          <AudioSettings setAudioSettings={setAudioSettings} />
          <OutputSettings setOutputSettings={setOutputSettings} />
        </div>
        <div>
          <VideoGenerator
            script={script}
            voiceSettings={voiceSettings}
            visualSettings={visualSettings}
            audioSettings={audioSettings}
            outputSettings={outputSettings}
            onVideoGenerated={(videoUrl) => {
              setVideoPreview(true)
              // Handle the generated video URL
            }}
          />

          {videoPreview && (
            <div className="mt-4">
              <p>Video Preview:</p>
              {/* Replace with actual video preview component */}
              <p>Video preview will be displayed here.</p>
            </div>
          )}
        </div>
      </div>
    </div>
  )
}

export default CreatePage
