import ffmpeg from "fluent-ffmpeg"
import path from "path"
import fs from "fs/promises"
import { wsManager } from "./websocket-manager"

export interface VideoGenerationOptions {
  script: string
  audioUrl: string
  voiceSettings: {
    speed: number
    pitch: number
  }
  visualSettings: {
    backgroundType: "gradient" | "solid" | "image" | "video"
    backgroundColor?: string
    backgroundImage?: string
    textStyle: string
    transitions: string
  }
  audioSettings: {
    backgroundMusic?: string
    musicVolume: number
    voiceVolume: number
  }
  outputSettings: {
    quality: "720p" | "1080p" | "4k"
    aspectRatio: "16:9" | "9:16" | "1:1"
    format: "mp4" | "mov" | "webm"
  }
}

export interface VideoProcessingProgress {
  stage: "preparing" | "generating_audio" | "creating_visuals" | "compositing" | "finalizing" | "complete" | "error"
  progress: number
  message: string
  estimatedTimeRemaining?: number
  outputUrl?: string
  error?: string
}

export class VideoProcessor {
  private outputDir: string
  private tempDir: string
  private assetsDir: string

  constructor() {
    this.outputDir = path.join(process.cwd(), "public", "generated-videos")
    this.tempDir = path.join(process.cwd(), "temp")
    this.assetsDir = path.join(process.cwd(), "public", "assets")
    this.ensureDirectories()
  }

  private async ensureDirectories() {
    await fs.mkdir(this.outputDir, { recursive: true })
    await fs.mkdir(this.tempDir, { recursive: true })
    await fs.mkdir(this.assetsDir, { recursive: true })
    await fs.mkdir(path.join(this.assetsDir, "backgrounds"), { recursive: true })
    await fs.mkdir(path.join(this.assetsDir, "music"), { recursive: true })
    await fs.mkdir(path.join(this.assetsDir, "fonts"), { recursive: true })
  }

  async generateVideo(projectId: string, options: VideoGenerationOptions): Promise<string> {
    const outputPath = path.join(this.outputDir, `${projectId}.${options.outputSettings.format}`)
    const tempVideoPath = path.join(this.tempDir, `${projectId}_temp.mp4`)
    const tempAudioPath = path.join(this.tempDir, `${projectId}_audio.wav`)

    try {
      // Stage 1: Prepare assets
      this.broadcastProgress(projectId, {
        stage: "preparing",
        progress: 10,
        message: "Preparing video assets...",
        estimatedTimeRemaining: 120,
      })

      await this.prepareAssets(projectId, options)

      // Stage 2: Generate visuals
      this.broadcastProgress(projectId, {
        stage: "creating_visuals",
        progress: 30,
        message: "Creating visual elements...",
        estimatedTimeRemaining: 90,
      })

      const visualPath = await this.generateVisuals(projectId, options)

      // Stage 3: Process audio
      this.broadcastProgress(projectId, {
        stage: "generating_audio",
        progress: 50,
        message: "Processing audio track...",
        estimatedTimeRemaining: 60,
      })

      const audioPath = await this.processAudio(projectId, options, tempAudioPath)

      // Stage 4: Composite video
      this.broadcastProgress(projectId, {
        stage: "compositing",
        progress: 70,
        message: "Compositing final video...",
        estimatedTimeRemaining: 30,
      })

      await this.compositeVideo(visualPath, audioPath, tempVideoPath, options, projectId)

      // Stage 5: Finalize
      this.broadcastProgress(projectId, {
        stage: "finalizing",
        progress: 90,
        message: "Finalizing video...",
        estimatedTimeRemaining: 10,
      })

      await this.finalizeVideo(tempVideoPath, outputPath, options, projectId)

      // Cleanup temp files
      await this.cleanup(projectId)

      const outputUrl = `/generated-videos/${projectId}.${options.outputSettings.format}`

      // Broadcast completion
      this.broadcastProgress(projectId, {
        stage: "complete",
        progress: 100,
        message: "Video generation complete!",
        estimatedTimeRemaining: 0,
        outputUrl,
      })

      // Also broadcast via the complete method
      wsManager.broadcastComplete(projectId, outputUrl)

      return outputUrl
    } catch (error) {
      const errorMessage = error instanceof Error ? error.message : "Unknown error"

      this.broadcastProgress(projectId, {
        stage: "error",
        progress: 0,
        message: `Error: ${errorMessage}`,
        error: errorMessage,
      })

      wsManager.broadcastError(projectId, errorMessage)
      throw error
    }
  }

  private broadcastProgress(projectId: string, progress: VideoProcessingProgress) {
    wsManager.broadcastProgress(projectId, progress)
  }

  private async prepareAssets(projectId: string, options: VideoGenerationOptions) {
    // Create project-specific temp directory
    const projectTempDir = path.join(this.tempDir, projectId)
    await fs.mkdir(projectTempDir, { recursive: true })

    // Prepare background assets
    if (options.visualSettings.backgroundType === "image" && options.visualSettings.backgroundImage) {
      const bgPath = path.join(projectTempDir, "background.jpg")
      await this.createPlaceholderImage(bgPath, 1920, 1080)
    }

    // Prepare music assets
    if (options.audioSettings.backgroundMusic) {
      const musicPath = path.join(projectTempDir, "music.mp3")
      await this.getBackgroundMusic(options.audioSettings.backgroundMusic, musicPath)
    }

    // Simulate some processing time and send intermediate updates
    await new Promise((resolve) => setTimeout(resolve, 1000))
    this.broadcastProgress(projectId, {
      stage: "preparing",
      progress: 15,
      message: "Assets prepared, setting up workspace...",
      estimatedTimeRemaining: 110,
    })
  }

  private async generateVisuals(projectId: string, options: VideoGenerationOptions): Promise<string> {
    const projectTempDir = path.join(this.tempDir, projectId)
    const visualPath = path.join(projectTempDir, "visuals.mp4")

    const { width, height } = this.getResolution(options.outputSettings.quality, options.outputSettings.aspectRatio)

    return new Promise((resolve, reject) => {
      let command = ffmpeg()

      // Create background
      if (options.visualSettings.backgroundType === "gradient") {
        command = command.input(
          `color=c=${options.visualSettings.backgroundColor || "#6366f1"}:size=${width}x${height}:duration=30`,
        )
      } else if (options.visualSettings.backgroundType === "solid") {
        command = command.input(
          `color=c=${options.visualSettings.backgroundColor || "#ffffff"}:size=${width}x${height}:duration=30`,
        )
      } else if (options.visualSettings.backgroundType === "image") {
        const bgPath = path.join(projectTempDir, "background.jpg")
        command = command.input(bgPath).inputOptions(["-loop", "1", "-t", "30"])
      }

      // Add text overlay with script content
      const textFilter = this.createTextFilter(options.script, options.visualSettings.textStyle, width, height)

      command
        .videoFilters([`scale=${width}:${height}`, textFilter])
        .outputOptions(["-c:v", "libx264", "-preset", "medium", "-crf", "23", "-pix_fmt", "yuv420p"])
        .output(visualPath)
        .on("progress", (progress) => {
          // FFmpeg progress updates
          const percent = Math.min(45, 30 + (progress.percent || 0) * 0.15)
          this.broadcastProgress(projectId, {
            stage: "creating_visuals",
            progress: percent,
            message: `Rendering visuals... ${Math.round(progress.percent || 0)}%`,
            estimatedTimeRemaining: 75,
          })
        })
        .on("end", () => resolve(visualPath))
        .on("error", reject)
        .run()
    })
  }

  private async processAudio(projectId: string, options: VideoGenerationOptions, outputPath: string): Promise<string> {
    const projectTempDir = path.join(this.tempDir, projectId)

    return new Promise((resolve, reject) => {
      let command = ffmpeg()

      // Create a simple voice audio file for demo
      const voiceAudioPath = path.join(projectTempDir, "voice.wav")

      // First create the voice audio
      ffmpeg()
        .input("anullsrc=channel_layout=stereo:sample_rate=48000")
        .inputOptions(["-t", "10"])
        .audioFilters(["volume=0.8"])
        .output(voiceAudioPath)
        .on("end", () => {
          // Now process the audio mixing
          command = ffmpeg().input(voiceAudioPath)

          if (options.audioSettings.backgroundMusic) {
            const musicPath = path.join(projectTempDir, "music.mp3")
            command = command.input(musicPath)

            command = command
              .audioFilters([
                `[0:a]volume=${options.audioSettings.voiceVolume / 100}[voice]`,
                `[1:a]volume=${options.audioSettings.musicVolume / 100}[music]`,
                `[voice][music]amix=inputs=2:duration=first[out]`,
              ])
              .outputOptions(["-map", "[out]"])
          } else {
            command = command.audioFilters([`volume=${options.audioSettings.voiceVolume / 100}`])
          }

          command
            .audioCodec("pcm_s16le")
            .output(outputPath)
            .on("progress", (progress) => {
              const percent = Math.min(65, 50 + (progress.percent || 0) * 0.15)
              this.broadcastProgress(projectId, {
                stage: "generating_audio",
                progress: percent,
                message: `Processing audio... ${Math.round(progress.percent || 0)}%`,
                estimatedTimeRemaining: 45,
              })
            })
            .on("end", () => resolve(outputPath))
            .on("error", reject)
            .run()
        })
        .on("error", reject)
        .run()
    })
  }

  private async compositeVideo(
    visualPath: string,
    audioPath: string,
    outputPath: string,
    options: VideoGenerationOptions,
    projectId: string,
  ): Promise<void> {
    return new Promise((resolve, reject) => {
      ffmpeg()
        .input(visualPath)
        .input(audioPath)
        .outputOptions(["-c:v", "libx264", "-c:a", "aac", "-preset", "medium", "-crf", "23", "-shortest"])
        .output(outputPath)
        .on("progress", (progress) => {
          const percent = Math.min(85, 70 + (progress.percent || 0) * 0.15)
          this.broadcastProgress(projectId, {
            stage: "compositing",
            progress: percent,
            message: `Compositing video... ${Math.round(progress.percent || 0)}%`,
            estimatedTimeRemaining: 20,
          })
        })
        .on("end", resolve)
        .on("error", reject)
        .run()
    })
  }

  private async finalizeVideo(
    inputPath: string,
    outputPath: string,
    options: VideoGenerationOptions,
    projectId: string,
  ): Promise<void> {
    const { width, height } = this.getResolution(options.outputSettings.quality, options.outputSettings.aspectRatio)

    return new Promise((resolve, reject) => {
      const command = ffmpeg(inputPath)
      const encodingSettings = this.getEncodingSettings(options.outputSettings.quality)

      command
        .videoFilters([`scale=${width}:${height}`])
        .outputOptions(encodingSettings)
        .output(outputPath)
        .on("progress", (progress) => {
          const percent = Math.min(99, 90 + (progress.percent || 0) * 0.09)
          this.broadcastProgress(projectId, {
            stage: "finalizing",
            progress: percent,
            message: `Finalizing video... ${Math.round(progress.percent || 0)}%`,
            estimatedTimeRemaining: 5,
          })
        })
        .on("end", resolve)
        .on("error", reject)
        .run()
    })
  }

  private createTextFilter(script: string, textStyle: string, width: number, height: number): string {
    const fontSize = Math.floor(width / 25)
    const fontColor = textStyle === "dark" ? "white" : "black"
    return `drawtext=text='${script.replace(/'/g, "\\'")}':fontcolor=${fontColor}:fontsize=${fontSize}:x=(w-text_w)/2:y=(h-text_h)/2:enable='between(t,0,30)'`
  }

  private getResolution(quality: string, aspectRatio: string): { width: number; height: number } {
    const resolutions = {
      "720p": {
        "16:9": { width: 1280, height: 720 },
        "9:16": { width: 720, height: 1280 },
        "1:1": { width: 720, height: 720 },
      },
      "1080p": {
        "16:9": { width: 1920, height: 1080 },
        "9:16": { width: 1080, height: 1920 },
        "1:1": { width: 1080, height: 1080 },
      },
      "4k": {
        "16:9": { width: 3840, height: 2160 },
        "9:16": { width: 2160, height: 3840 },
        "1:1": { width: 2160, height: 2160 },
      },
    }

    return resolutions[quality as keyof typeof resolutions][aspectRatio as keyof (typeof resolutions)["720p"]]
  }

  private getEncodingSettings(quality: string): string[] {
    const settings = {
      "720p": ["-c:v", "libx264", "-preset", "medium", "-crf", "23", "-c:a", "aac", "-b:a", "128k"],
      "1080p": ["-c:v", "libx264", "-preset", "medium", "-crf", "21", "-c:a", "aac", "-b:a", "192k"],
      "4k": ["-c:v", "libx264", "-preset", "slow", "-crf", "18", "-c:a", "aac", "-b:a", "256k"],
    }

    return settings[quality as keyof typeof settings] || settings["1080p"]
  }

  private async createPlaceholderImage(outputPath: string, width: number, height: number) {
    return new Promise<void>((resolve, reject) => {
      ffmpeg()
        .input(`color=c=#6366f1:size=${width}x${height}:duration=1`)
        .outputOptions(["-vframes", "1"])
        .output(outputPath)
        .on("end", resolve)
        .on("error", reject)
        .run()
    })
  }

  private async getBackgroundMusic(musicType: string, outputPath: string) {
    return new Promise<void>((resolve, reject) => {
      ffmpeg()
        .input("anullsrc=channel_layout=stereo:sample_rate=48000")
        .inputOptions(["-t", "30"])
        .audioFilters(["volume=0.1"])
        .output(outputPath)
        .on("end", resolve)
        .on("error", reject)
        .run()
    })
  }

  private async cleanup(projectId: string) {
    const projectTempDir = path.join(this.tempDir, projectId)
    try {
      await fs.rm(projectTempDir, { recursive: true, force: true })
    } catch (error) {
      console.warn(`Failed to cleanup temp directory for project ${projectId}:`, error)
    }
  }
}
