import fs from 'fs/promises';
import path from 'path';
import { exec } from 'child_process';
import { promisify } from 'util';
import fetch from 'node-fetch';
import { fileURLToPath } from 'url';
import { dirname } from 'path';
import FormData from 'form-data';
import { google } from 'googleapis';
import readline from 'readline';
import cron from 'node-cron';
import dotenv from 'dotenv';
import { createObjectCsvWriter } from 'csv-writer';
import { TwitterApi } from 'twitter-api-v2';
import { facebook } from 'fb-api-promises';

// Load environment variables
dotenv.config();

// Convert exec to Promise-based
const execAsync = promisify(exec);

// Get current directory
const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);

// Load configuration from file if it exists, otherwise use defaults
let CONFIG;
try {
  const configFile = await fs.readFile(path.join(__dirname, 'config.json'), 'utf-8');
  CONFIG = JSON.parse(configFile);
  console.log("Loaded configuration from config.json");
} catch (error) {
  // Default configuration
  CONFIG = {
    // API Keys (replace with your own)
    OPENAI_API_KEY: process.env.OPENAI_API_KEY || "your-openai-api-key",
    PEXELS_API_KEY: process.env.PEXELS_API_KEY || "your-pexels-api-key",
    
    // Directories
    SCRIPTS_DIR: path.join(__dirname, "scripts"),
    VOICEOVERS_DIR: path.join(__dirname, "voiceovers"),
    MEDIA_DIR: path.join(__dirname, "media"),
    PROCESSED_MEDIA_DIR: path.join(__dirname, "processed_media"),
    ZOOMED_MEDIA_DIR: path.join(__dirname, "zoomed_media"),
    TRANSITIONS_DIR: path.join(__dirname, "transitions"),
    OVERLAYS_DIR: path.join(__dirname, "overlays"),
    MUSIC_DIR: path.join(__dirname, "music"),
    OUTPUT_DIR: path.join(__dirname, "output"),
    SUBTITLES_DIR: path.join(__dirname, "subtitles"),
    THUMBNAILS_DIR: path.join(__dirname, "thumbnails"),
    ANALYTICS_DIR: path.join(__dirname, "analytics"),
    LOGS_DIR: path.join(__dirname, "logs"),
    TEMP_DIR: path.join(__dirname, "temp"),
    
    // Default settings
    DEFAULT_RESOLUTION: "2560x1440",
    DEFAULT_FPS: 60,
    DEFAULT_VOICE: "onyx", // OpenAI voice
    DEFAULT_ZOOM_DURATION: 15,
    DEFAULT_CLIP_DURATION: 15,
    DEFAULT_TRANSITION_DURATION: 1,
    DEFAULT_MUSIC_VOLUME: 0.33,
    DEFAULT_VOICE_VOLUME: 1.0,
    
    // YouTube settings
    YOUTUBE_CATEGORY_ID: "27", // Education
    YOUTUBE_TAGS: ["educational", "faceless", "learning"],
    YOUTUBE_PRIVACY_STATUS: "private", // Start with private, then change to public after review
    
    // Social media settings
    ENABLE_TWITTER_SHARING: false,
    ENABLE_FACEBOOK_SHARING: false,
    
    // Scheduling settings
    UPLOAD_SCHEDULE: "0 12 * * 1,4", // Monday and Thursday at noon
    
    // Analytics settings
    ANALYTICS_ENABLED: true,
    ANALYTICS_INTERVAL_DAYS: 7,
    
    // Comment management
    AUTO_COMMENT_REPLIES: true,
    COMMENT_CHECK_INTERVAL_HOURS: 12,
    
    // Error handling
    MAX_RETRIES: 3,
    RETRY_DELAY_MS: 5000,
    
    // Watermark settings
    WATERMARK_ENABLED: true,
    WATERMARK_PATH: path.join(__dirname, "overlays", "watermark.png"),
    WATERMARK_POSITION: "bottomRight", // topLeft, topRight, bottomLeft, bottomRight
    
    // End screen settings
    END_SCREEN_ENABLED: true,
    END_SCREEN_DURATION: 20, // seconds
    END_SCREEN_TEMPLATE: path.join(__dirname, "overlays", "end_screen.png"),
    
    // A/B Testing
    ENABLE_AB_TESTING: false,
    AB_TEST_VARIANTS: 2, // Number of thumbnail/title variants to test
    
    // Performance optimization
    FFMPEG_THREADS: 0, // 0 means auto-detect (use all available cores)
    FFMPEG_PRESET: "medium", // ultrafast, superfast, veryfast, faster, fast, medium, slow, slower, veryslow
    
    // Cleanup settings
    AUTO_CLEANUP: true,
    KEEP_TEMP_FILES: false,
    CLEANUP_AFTER_DAYS: 7,
  };
  
  // Save default config to file
  try {
    await fs.mkdir(path.dirname(path.join(__dirname, 'config.json')), { recursive: true });
    await fs.writeFile(path.join(__dirname, 'config.json'), JSON.stringify(CONFIG, null, 2));
    console.log("Created default configuration file: config.json");
  } catch (configWriteError) {
    console.error("Error creating config file:", configWriteError);
  }
}

// Validate required environment variables
function validateEnvironment() {
  const requiredVars = [
    'OPENAI_API_KEY',
    'PEXELS_API_KEY'
  ];
  
  const missingVars = requiredVars.filter(varName => !process.env[varName]);
  
  if (missingVars.length > 0) {
    console.error(`ERROR: Missing required environment variables: ${missingVars.join(', ')}`);
    console.error('Please set these variables in your .env file or environment before running the script.');
    process.exit(1);
  }
  
  // Check for YouTube upload variables if upload is enabled
  if (process.argv.includes('upload')) {
    const youtubeVars = [
      'YOUTUBE_CLIENT_ID',
      'YOUTUBE_CLIENT_SECRET'
    ];
    
    const missingYoutubeVars = youtubeVars.filter(varName => !process.env[varName]);
    
    if (missingYoutubeVars.length > 0) {
      console.error(`ERROR: YouTube upload requested but missing required variables: ${missingYoutubeVars.join(', ')}`);
      console.error('Please set these variables in your .env file or environment before uploading to YouTube.');
      process.exit(1);
    }
  }
  
  console.log("Environment validation passed.");
}

// Setup logging
async function setupLogging() {
  const logFile = path.join(CONFIG.LOGS_DIR, `log_${new Date().toISOString().replace(/:/g, '-')}.txt`);
  
  // Create a write stream to the log file
  await fs.mkdir(CONFIG.LOGS_DIR, { recursive: true });
  
  // Override console.log, console.error, etc.
  const originalConsoleLog = console.log;
  const originalConsoleError = console.error;
  const originalConsoleWarn = console.warn;
  
  console.log = async function(...args) {
    const message = args.map(arg => 
      typeof arg === 'object' ? JSON.stringify(arg) : arg
    ).join(' ');
    const logMessage = `[${new Date().toISOString()}] [INFO] ${message}\n`;
    
    originalConsoleLog.apply(console, args);
    await fs.appendFile(logFile, logMessage).catch(err => {
      originalConsoleError("Error writing to log file:", err);
    });
  };
  
  console.error = async function(...args) {
    const message = args.map(arg => 
      typeof arg === 'object' ? JSON.stringify(arg) : arg
    ).join(' ');
    const logMessage = `[${new Date().toISOString()}] [ERROR] ${message}\n`;
    
    originalConsoleError.apply(console, args);
    await fs.appendFile(logFile, logMessage).catch(err => {
      originalConsoleError("Error writing to log file:", err);
    });
  };
  
  console.warn = async function(...args) {
    const message = args.map(arg => 
      typeof arg === 'object' ? JSON.stringify(arg) : arg
    ).join(' ');
    const logMessage = `[${new Date().toISOString()}] [WARN] ${message}\n`;
    
    originalConsoleWarn.apply(console, args);
    await fs.appendFile(logFile, logMessage).catch(err => {
      originalConsoleError("Error writing to log file:", err);
    });
  };
  
  return logFile;
}

// Create all required directories
async function createDirectories() {
  console.log("Creating directories...");
  const dirs = Object.values(CONFIG).filter(value => 
    typeof value === 'string' && value.includes(__dirname)
  );
  
  for (const dir of dirs) {
    try {
      await fs.mkdir(dir, { recursive: true });
      console.log(`Created directory: ${dir}`);
    } catch (error) {
      console.error(`Error creating directory ${dir}:`, error);
    }
  }
}

// Check for required files and create placeholders if needed
async function checkRequiredFiles() {
  console.log("Checking for required files...");
  
  const requiredFiles = [
    {
      path: path.join(CONFIG.TRANSITIONS_DIR, "transition.mp4"),
      message: "Transition file not found. Please add a transition video file."
    },
    {
      path: path.join(CONFIG.TRANSITIONS_DIR, "transition_sfx.mp3"),
      message: "Transition sound effect not found. Please add a transition sound effect file."
    },
    {
      path: path.join(CONFIG.OVERLAYS_DIR, "cinematic.cube"),
      message: "LUT file not found. Please add a LUT file for color grading."
    },
    {
      path: path.join(CONFIG.OVERLAYS_DIR, "8mm.mov"),
      message: "Overlay file not found. Please add an overlay file."
    },
    {
      path: path.join(CONFIG.OVERLAYS_DIR, "film_grain.mp4"),
      message: "Film grain overlay not found. Please add a film grain overlay file."
    },
    {
      path: path.join(CONFIG.MUSIC_DIR, "background_music.mp3"),
      message: "Background music not found. Please add a background music file."
    },
    {
      path: path.join(CONFIG.OVERLAYS_DIR, "watermark.png"),
      message: "Watermark not found. Please add a watermark image file."
    },
    {
      path: path.join(CONFIG.OVERLAYS_DIR, "end_screen.png"),
      message: "End screen template not found. Please add an end screen template image."
    }
  ];
  
  let missingFiles = false;
  
  for (const file of requiredFiles) {
    try {
      await fs.access(file.path);
      console.log(`Found required file: ${file.path}`);
    } catch (error) {
      console.warn(file.message);
      missingFiles = true;
    }
  }
  
  if (missingFiles) {
    console.warn("Some required files are missing. Please add them before running the script.");
    console.warn("You can continue, but some features may not work properly.");
  }
}

// Check if FFmpeg is installed
async function checkFFmpeg() {
  try {
    await execAsync('ffmpeg -version');
    console.log("FFmpeg is installed and working.");
    return true;
  } catch (error) {
    console.error("ERROR: FFmpeg is not installed or not in PATH.");
    console.error("Please install FFmpeg before running this script: https://ffmpeg.org/download.html");
    return false;
  }
}

// Cleanup old files
async function cleanupOldFiles() {
  if (!CONFIG.AUTO_CLEANUP) {
    console.log("Auto cleanup disabled, skipping...");
    return;
  }
  
  console.log("Cleaning up old files...");
  
  const cleanupDirs = [
    CONFIG.TEMP_DIR,
    CONFIG.PROCESSED_MEDIA_DIR,
    CONFIG.ZOOMED_MEDIA_DIR
  ];
  
  if (CONFIG.KEEP_TEMP_FILES === false) {
    cleanupDirs.push(CONFIG.OUTPUT_DIR);
  }
  
  const now = Date.now();
  const cutoffTime = now - (CONFIG.CLEANUP_AFTER_DAYS * 24 * 60 * 60 * 1000);
  
  for (const dir of cleanupDirs) {
    try {
      const files = await fs.readdir(dir);
      
      for (const file of files) {
        const filePath = path.join(dir, file);
        const stats = await fs.stat(filePath);
        
        if (stats.isDirectory()) {
          // Check if directory name is a timestamp
          const dirTimestamp = parseInt(file);
          if (!isNaN(dirTimestamp) && dirTimestamp < cutoffTime) {
            console.log(`Removing old directory: ${filePath}`);
            await fs.rm(filePath, { recursive: true, force: true });
          }
        } else if (stats.isFile() && stats.mtimeMs < cutoffTime) {
          // Check if file is older than cutoff
          console.log(`Removing old file: ${filePath}`);
          await fs.unlink(filePath);
        }
      }
    } catch (error) {
      console.warn(`Error cleaning up directory ${dir}:`, error);
    }
  }
  
  console.log("Cleanup complete.");
}

// Retry mechanism for API calls
async function withRetry(fn, maxRetries = CONFIG.MAX_RETRIES, delay = CONFIG.RETRY_DELAY_MS) {
  let lastError;
  
  for (let attempt = 1; attempt <= maxRetries; attempt++) {
    try {
      return await fn();
    } catch (error) {
      lastError = error;
      console.warn(`Attempt ${attempt}/${maxRetries} failed: ${error.message}`);
      
      if (attempt < maxRetries) {
        const waitTime = delay * Math.pow(2, attempt - 1); // Exponential backoff
        console.log(`Waiting ${waitTime}ms before retry...`);
        await new Promise(resolve => setTimeout(resolve, waitTime));
      }
    }
  }
  
  throw new Error(`Failed after ${maxRetries} attempts. Last error: ${lastError.message}`);
}

// 0. CONTENT RESEARCH
async function researchContent(topic) {
  console.log(`Researching content for topic: "${topic}"`);
  
  try {
    // Use OpenAI to research trending topics and keywords
    const response = await withRetry(() => fetch('https://api.openai.com/v1/chat/completions', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${CONFIG.OPENAI_API_KEY}`
      },
      body: JSON.stringify({
        model: "gpt-4o",
        messages: [
          {
            role: "system",
            content: "You are a YouTube SEO and content research expert. Your task is to analyze topics and provide detailed content research."
          },
          {
            role: "user",
            content: `Perform comprehensive content research for a YouTube video on "${topic}".
            
            Please provide:
            1. 5 trending subtopics related to this main topic
            2. 10 high-volume search keywords related to this topic
            3. 5 potential video titles that would perform well in search
            4. 3 competitor videos on this topic and what they're missing
            5. 5 questions people commonly ask about this topic
            
            Format your response as JSON with the following structure:
            {
              "subtopics": ["subtopic1", "subtopic2", ...],
              "keywords": ["keyword1", "keyword2", ...],
              "titles": ["title1", "title2", ...],
              "competitors": [
                {"title": "Competitor Title 1", "url": "URL", "gap": "What they're missing"},
                ...
              ],
              "questions": ["question1", "question2", ...]
            }`
          }
        ],
        temperature: 0.7,
        response_format: { type: "json_object" }
      })
    }));
    
    const data = await response.json();
    
    if (!data.choices || !data.choices[0] || !data.choices[0].message) {
      throw new Error(`OpenAI API error: ${JSON.stringify(data)}`);
    }
    
    const researchContent = JSON.parse(data.choices[0].message.content);
    
    // Save research to file
    const researchFileName = `${topic.replace(/\s+/g, '_')}_research.json`;
    const researchPath = path.join(CONFIG.SCRIPTS_DIR, researchFileName);
    await fs.mkdir(path.dirname(researchPath), { recursive: true });
    await fs.writeFile(researchPath, JSON.stringify(researchContent, null, 2));
    
    console.log(`Content research saved to: ${researchPath}`);
    return researchContent;
  } catch (error) {
    console.error("Error researching content:", error);
    throw error;
  }
}

// 1. SCRIPT CREATION (Using OpenAI)
async function generateScript(videoTitle, contentResearch = null) {
  console.log(`Generating script for: "${videoTitle}"`);
  
  try {
    let promptContent = `Create an educational YouTube video script on the topic: "${videoTitle}".
            
    The script should be composed of 12 distinct sections:
    - An introduction (500 words)
    - 10 unique subsections (1000 words each)
    - An outro (500 words)
    
    In total, the script should be approximately 11,000 words.
    
    Strictly avoid including production notes, voiceover instructions, or visual cues.
    Concentrate solely on the written content that will be spoken in the video.
    Do not include any other instructions or text besides the actual script content.
    
    Make the content engaging, informative, and suitable for a YouTube audience.`;
    
    // If we have content research, enhance the prompt
    if (contentResearch) {
      promptContent += `\n\nIncorporate the following research into your script:
      
      Keywords to include: ${contentResearch.keywords.join(', ')}
      
      Questions to answer in the content:
      ${contentResearch.questions.map(q => `- ${q}`).join('\n')}
      
      Subtopics to cover:
      ${contentResearch.subtopics.map(s => `- ${s}`).join('\n')}`;
    }
    
    const response = await withRetry(() => fetch('https://api.openai.com/v1/chat/completions', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${CONFIG.OPENAI_API_KEY}`
      },
      body: JSON.stringify({
        model: "gpt-4o",
        messages: [
          {
            role: "system",
            content: `You are a highly awarded Hollywood screenwriter and academy award winning film writer. 
            You create educational YouTube video scripts that are engaging, informative, and well-structured.`
          },
          {
            role: "user",
            content: promptContent
          }
        ],
        temperature: 0.7,
        max_tokens: 4000
      })
    }));
    
    const data = await response.json();
    
    if (!data.choices || !data.choices[0] || !data.choices[0].message) {
      throw new Error(`OpenAI API error: ${JSON.stringify(data)}`);
    }
    
    const scriptContent = data.choices[0].message.content;
    
    // Save script to file
    const scriptFileName = `${videoTitle.replace(/\s+/g, '_')}_script.txt`;
    const scriptPath = path.join(CONFIG.SCRIPTS_DIR, scriptFileName);
    await fs.mkdir(path.dirname(scriptPath), { recursive: true });
    await fs.writeFile(scriptPath, scriptContent);
    
    console.log(`Script saved to: ${scriptPath}`);
    return scriptPath;
  } catch (error) {
    console.error("Error generating script:", error);
    throw error;
  }
}

// 2. VOICEOVER GENERATION
async function generateVoiceover(scriptPath) {
  console.log(`Generating voiceover for script: ${scriptPath}`);
  
  try {
    // Read script content
    const scriptContent = await fs.readFile(scriptPath, 'utf-8');
    const scriptFileName = path.basename(scriptPath, '.txt');
    const outputAudioFile = path.join(CONFIG.VOICEOVERS_DIR, `${scriptFileName}.mp3`);
    
    // Create voiceovers directory if it doesn't exist
    await fs.mkdir(CONFIG.VOICEOVERS_DIR, { recursive: true });
    
    // Split text into chunks (OpenAI has a limit)
    const maxLength = 4000;
    const chunks = [];
    for (let i = 0; i < scriptContent.length; i += maxLength) {
      chunks.push(scriptContent.slice(i, i + maxLength));
    }
    
    // Generate speech for each chunk
    const tempFiles = [];
    for (let i = 0; i < chunks.length; i++) {
      const chunk = chunks[i];
      const tempFile = path.join(CONFIG.VOICEOVERS_DIR, `temp_${i}.mp3`);
      tempFiles.push(tempFile);
      
      console.log(`Generating speech for chunk ${i+1}/${chunks.length}`);
      
      const response = await withRetry(() => fetch('https://api.openai.com/v1/audio/speech', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Authorization': `Bearer ${CONFIG.OPENAI_API_KEY}`
        },
        body: JSON.stringify({
          model: "tts-1-hd",
          voice: CONFIG.DEFAULT_VOICE,
          input: chunk
        })
      }));
      
      if (!response.ok) {
        const errorText = await response.text();
        throw new Error(`OpenAI API error: ${response.status} ${errorText}`);
      }
      
      // Save audio chunk to file
      const buffer = await response.arrayBuffer();
      await fs.writeFile(tempFile, Buffer.from(buffer));
      console.log(`Saved chunk to ${tempFile}`);
    }
    
    // Combine audio chunks using FFmpeg
    console.log("Combining audio chunks...");
    const fileList = path.join(CONFIG.VOICEOVERS_DIR, 'file_list.txt');
    let fileListContent = '';
    for (const tempFile of tempFiles) {
      fileListContent += `file '${tempFile}'\n`;
    }
    await fs.writeFile(fileList, fileListContent);
    
    await execAsync(`ffmpeg -f concat -safe 0 -i "${fileList}" -c copy "${outputAudioFile}"`);
    
    // Clean up temp files
    console.log("Cleaning up temporary files...");
    await fs.unlink(fileList).catch(err => console.warn("Error deleting file list:", err));
    for (const tempFile of tempFiles) {
      await fs.unlink(tempFile).catch(err => console.warn(`Error deleting temp file ${tempFile}:`, err));
    }
    
    console.log(`Voiceover saved to: ${outputAudioFile}`);
    return outputAudioFile;
  } catch (error) {
    console.error("Error generating voiceover:", error);
    throw error;
  }
}

// 3. VIDEO DOWNLOAD
async function downloadVideos(keyword, numberOfVideos) {
  console.log(`Downloading ${numberOfVideos} videos for keyword: "${keyword}"`);
  
  try {
    const response = await withRetry(() => fetch(`https://api.pexels.com/videos/search?query=${encodeURIComponent(keyword)}&per_page=${numberOfVideos}`, {
      headers: {
        'Authorization': CONFIG.PEXELS_API_KEY
      }
    }));
    
    const data = await response.json();
    const videos = data.videos;
    
    if (!videos || videos.length === 0) {
      throw new Error(`No videos found for keyword: ${keyword}`);
    }
    
    const downloadDir = path.join(CONFIG.MEDIA_DIR, keyword.replace(/\s+/g, '_'));
    await fs.mkdir(downloadDir, { recursive: true });
    
    const downloadedFiles = [];
    for (let i = 0; i < Math.min(videos.length, numberOfVideos); i++) {
      const video = videos[i];
      // Get the highest quality video file
      const videoFile = video.video_files.reduce((prev, curr) => 
        (curr.quality === 'hd' || curr.height > prev.height) ? curr : prev
      );
      
      const fileName = `${video.id}.mp4`;
      const filePath = path.join(downloadDir, fileName);
      
      console.log(`Downloading video ${i+1}/${numberOfVideos}: ${fileName}`);
      
      const videoResponse = await withRetry(() => fetch(videoFile.link));
      const buffer = await videoResponse.arrayBuffer();
      await fs.writeFile(filePath, Buffer.from(buffer));
      
      downloadedFiles.push(filePath);
      console.log(`Downloaded ${fileName}`);
    }
    
    console.log(`Downloaded ${downloadedFiles.length} videos to ${downloadDir}`);
    return downloadedFiles;
  } catch (error) {
    console.error("Error downloading videos:", error);
    throw error;
  }
}

// 4. PROCESS MEDIA
async function processMedia(mediaFiles, resolution = CONFIG.DEFAULT_RESOLUTION, fps = CONFIG.DEFAULT_FPS) {
  console.log("Processing media files...");
  
  const processedDir = path.join(CONFIG.PROCESSED_MEDIA_DIR, Date.now().toString());
  await fs.mkdir(processedDir, { recursive: true });
  
  const processedFiles = [];
  for (let i = 0; i < mediaFiles.length; i++) {
    const filePath = mediaFiles[i];
    const fileName = path.basename(filePath);
    const outputPath = path.join(processedDir, fileName);
    
    console.log(`Processing file ${i+1}/${mediaFiles.length}: ${fileName}`);
    
    try {
      const fileExt = path.extname(filePath).toLowerCase();
      if (['.png', '.jpg', '.jpeg'].includes(fileExt)) {
        // Process image
        await execAsync(`ffmpeg -i "${filePath}" -vf "scale=${resolution}" -compression_level 10 "${outputPath}"`);
      } else if (['.mp4', '.mov', '.avi'].includes(fileExt)) {
        // Process video
        await execAsync(`ffmpeg -i "${filePath}" -vf "scale=${resolution},fps=${fps}" -c:v libx264 -preset ${CONFIG.FFMPEG_PRESET} -threads ${CONFIG.FFMPEG_THREADS} -c:a aac "${outputPath}"`);
      } else {
        console.warn(`Skipping unsupported file: ${filePath}`);
        continue;
      }
      
      processedFiles.push(outputPath);
      console.log(`Processed ${fileName}`);
    } catch (error) {
      console.error(`Error processing file ${filePath}:`, error);
    }
  }
  
  console.log(`Processed ${processedFiles.length} files to ${processedDir}`);
  return processedFiles;
}

// 5. APPLY ZOOM EFFECT
async function applyZoomEffect(mediaFiles, duration = CONFIG.DEFAULT_ZOOM_DURATION) {
  console.log("Applying zoom effect to media files...");
  
  const zoomedDir = path.join(CONFIG.ZOOMED_MEDIA_DIR, Date.now().toString());
  await fs.mkdir(zoomedDir, { recursive: true });
  
  const zoomedFiles = [];
  for (let i = 0; i < mediaFiles.length; i++) {
    const filePath = mediaFiles[i];
    const fileName = path.basename(filePath);
    const outputPath = path.join(zoomedDir, `zoomed_${fileName}`);
    
    console.log(`Applying zoom effect to file ${i+1}/${mediaFiles.length}: ${fileName}`);
    
    try {
      const fileExt = path.extname(filePath).toLowerCase();
      if (['.png', '.jpg', '.jpeg'].includes(fileExt)) {
        // Apply zoom to image
        const zoomCommand = `scale=8000:-1,zoompan=z='if(lte(zoom,1.001),1.5,max(1.001,zoom-0.0015))':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=${duration*CONFIG.DEFAULT_FPS}:s=${CONFIG.DEFAULT_RESOLUTION}:fps=${CONFIG.DEFAULT_FPS}`;
        await execAsync(`ffmpeg -i "${filePath}" -vf "${zoomCommand}" -t ${duration} -c:v libx264 -preset ${CONFIG.FFMPEG_PRESET} -threads ${CONFIG.FFMPEG_THREADS} -pix_fmt yuv420p "${outputPath}"`);
      } else if (['.mp4', '.mov', '.avi'].includes(fileExt)) {
        // Apply zoom to video
        const zoomCommand = `fps=${CONFIG.DEFAULT_FPS},scale=8000:-1,zoompan=z='pzoom+0.001':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s=${CONFIG.DEFAULT_RESOLUTION}:fps=${CONFIG.DEFAULT_FPS}`;
        await execAsync(`ffmpeg -i "${filePath}" -vf "${zoomCommand}" -c:v libx264 -preset ${CONFIG.FFMPEG_PRESET} -threads ${CONFIG.FFMPEG_THREADS} -pix_fmt yuv420p "${outputPath}"`);
      } else {
        console.warn(`Skipping unsupported file: ${filePath}`);
        continue;
      }
      
      zoomedFiles.push(outputPath);
      console.log(`Applied zoom effect to ${fileName}`);
    } catch (error) {
      console.error(`Error applying zoom effect to file ${filePath}:`, error);
    }
  }
  
  console.log(`Applied zoom effect to ${zoomedFiles.length} files to ${zoomedDir}`);
  return zoomedFiles;
}

// 6. ADD SFX TO TRANSITION
async function addSfxToTransition(transitionPath, sfxPath) {
  console.log("Adding sound effect to transition...");
  
  // Check if files exist
  try {
    await fs.access(transitionPath);
    await fs.access(sfxPath);
  } catch (error) {
    console.error(`Error accessing transition files: ${error.message}`);
    console.warn("Using placeholder transition. Please add proper transition files for better results.");
    
    // Create placeholder transition if needed
    const placeholderTransitionPath = path.join(CONFIG.TEMP_DIR, "placeholder_transition.mp4");
    await fs.mkdir(CONFIG.TEMP_DIR, { recursive: true });
    
    // Create a simple black to white fade as placeholder
    await execAsync(`ffmpeg -f lavfi -i color=c=black:s=${CONFIG.DEFAULT_RESOLUTION}:d=1 -vf "fade=t=out:st=0:d=1" -c:v libx264 -pix_fmt yuv420p "${placeholderTransitionPath}"`);
    
    return placeholderTransitionPath;
  }
  
  const outputFileName = `transition_with_sfx_${Date.now()}.mp4`;
  const outputPath = path.join(CONFIG.TRANSITIONS_DIR, outputFileName);
  
  try {
    await execAsync(`ffmpeg -i "${transitionPath}" -i "${sfxPath}" -c:v copy -map 0:v:0 -map 1:a:0 -shortest "${outputPath}"`);
    console.log(`Transition with SFX saved to: ${outputPath}`);
    return outputPath;
  } catch (error) {
    console.error("Error adding SFX to transition:", error);
    throw error;
  }
}

// 7. CONCATENATE VIDEOS WITH TRANSITIONS
async function concatenateVideosWithTransition(videoFiles, transitionPath, clipDuration = CONFIG.DEFAULT_CLIP_DURATION, transitionDuration = CONFIG.DEFAULT_TRANSITION_DURATION) {
  console.log("Concatenating videos with transitions...");
  
  const outputFileName = `concatenated_video_${Date.now()}.mp4`;
  const outputPath = path.join(CONFIG.OUTPUT_DIR, outputFileName);
  
  try {
    // Create output directory if it doesn't exist
    await fs.mkdir(CONFIG.OUTPUT_DIR, { recursive: true });
    
    // Create a temporary file list for FFmpeg
    const fileListPath = path.join(CONFIG.OUTPUT_DIR, 'concat_list.txt');
    let fileListContent = '';
    
    // Create temporary trimmed video files
    const tempFiles = [];
    for (let i = 0; i < videoFiles.length; i++) {
      const videoPath = videoFiles[i];
      const tempFile = path.join(CONFIG.OUTPUT_DIR, `temp_${i}.mp4`);
      tempFiles.push(tempFile);
      
      // Trim video to specified duration
      await execAsync(`ffmpeg -i "${videoPath}" -t ${clipDuration} -c:v libx264 -preset ${CONFIG.FFMPEG_PRESET} -threads ${CONFIG.FFMPEG_THREADS} -c:a aac "${tempFile}"`);
      
      // Add to file list
      fileListContent += `file '${tempFile}'\n`;
      
      // Add transition after each video (except the last one)
      if (i < videoFiles.length - 1) {
        const tempTransition = path.join(CONFIG.OUTPUT_DIR, `temp_transition_${i}.mp4`);
        tempFiles.push(tempTransition);
        
        // Trim transition to specified duration
        await execAsync(`ffmpeg -i "${transitionPath}" -t ${transitionDuration} -c:v libx264 -c:a aac "${tempTransition}"`);
        
        fileListContent += `file '${tempTransition}'\n`;
      }
    }
    
    await fs.writeFile(fileListPath, fileListContent);
    
    // Concatenate all files
    await execAsync(`ffmpeg -f concat -safe 0 -i "${fileListPath}" -c:v libx264 -preset ${CONFIG.FFMPEG_PRESET} -threads ${CONFIG.FFMPEG_THREADS} -c:a aac "${outputPath}"`);
    
    // Clean up temp files
    await fs.unlink(fileListPath).catch(err => console.warn("Error deleting file list:", err));
    for (const tempFile of tempFiles) {
      await fs.unlink(tempFile).catch(err => console.warn(`Error deleting temp file ${tempFile}:`, err));
    }
    
    console.log(`Concatenated video saved to: ${outputPath}`);
    return outputPath;
  } catch (error) {
    console.error("Error concatenating videos:", error);
    throw error;
  }
}

// 8. APPLY COLOR GRADING (LUT)
async function applyColorGrading(videoPath, lutPath) {
  console.log("Applying color grading...");
  
  // Check if LUT file exists
  try {
    await fs.access(lutPath);
  } catch (error) {
    console.warn(`LUT file not found: ${lutPath}`);
    console.warn("Skipping color grading. Please add a proper LUT file for better results.");
    return videoPath; // Return original video if LUT is missing
  }
  
  const outputFileName = `color_graded_${Date.now()}.mp4`;
  const outputPath = path.join(CONFIG.OUTPUT_DIR, outputFileName);
  
  try {
    await execAsync(`ffmpeg -i "${videoPath}" -vf "lut3d=${lutPath}" -c:v libx264 -preset ${CONFIG.FFMPEG_PRESET} -threads ${CONFIG.FFMPEG_THREADS} -c:a copy "${outputPath}"`);
    console.log(`Color-graded video saved to: ${outputPath}`);
    return outputPath;
  } catch (error) {
    console.error("Error applying color grading:", error);
    console.warn("Continuing with original video...");
    return videoPath; // Return original video if color grading fails
  }
}

// 9. ADD OVERLAYS AND WATERMARK
async function addOverlays(videoPath, overlay1Path, overlay2Path = null) {
  console.log("Adding overlays...");
  
  // Check if overlay files exist
  let overlay1Exists = false;
  let overlay2Exists = false;
  
  try {
    await fs.access(overlay1Path);
    overlay1Exists = true;
  } catch (error) {
    console.warn(`Overlay file not found: ${overlay1Path}`);
  }
  
  if (overlay2Path) {
    try {
      await fs.access(overlay2Path);
      overlay2Exists = true;
    } catch (error) {
      console.warn(`Second overlay file not found: ${overlay2Path}`);
    }
  }
  
  if (!overlay1Exists && (!overlay2Path || !overlay2Exists)) {
    console.warn("No overlay files found. Skipping overlay step.");
    return videoPath; // Return original video if no overlays are available
  }
  
  const outputFileName = `with_overlays_${Date.now()}.mp4`;
  const outputPath = path.join(CONFIG.OUTPUT_DIR, outputFileName);
  
  try {
    // Get video duration
    const { stdout: durationOutput } = await execAsync(`ffprobe -v error -show_entries format=duration -of default=noprint_wrappers=1:nokey=1 "${videoPath}"`);
    const videoDuration = parseFloat(durationOutput.trim());
    
    // Prepare FFmpeg command
    let filterComplex = '';
    
    // Add watermark if enabled
    const watermarkExists = CONFIG.WATERMARK_ENABLED && await fs.access(CONFIG.WATERMARK_PATH).then(() => true).catch(() => false);
    
    if (watermarkExists) {
      let watermarkPosition;
      switch (CONFIG.WATERMARK_POSITION) {
        case 'topLeft':
          watermarkPosition = '10:10';
          break;
        case 'topRight':
          watermarkPosition = 'main_w-overlay_w-10:10';
          break;
        case 'bottomLeft':
          watermarkPosition = '10:main_h-overlay_h-10';
          break;
        case 'bottomRight':
        default:
          watermarkPosition = 'main_w-overlay_w-10:main_h-overlay_h-10';
          break;
      }
      
      // Add watermark to filter complex
      if (overlay1Exists && overlay2Exists) {
        filterComplex = `[0:v][1:v]overlay=format=yuv420[temp1];[temp1][2:v]overlay=format=yuv420[temp2];[temp2][3:v]overlay=${watermarkPosition}:format=yuv420[outv]`;
        await execAsync(`ffmpeg -i "${videoPath}" -i "${overlay1Path}" -i "${overlay2Path}" -i "${CONFIG.WATERMARK_PATH}" -filter_complex "${filterComplex}" -map "[outv]" -map 0:a -c:v libx264 -preset ${CONFIG.FFMPEG_PRESET} -threads ${CONFIG.FFMPEG_THREADS} -c:a copy "${outputPath}"`);
      } else if (overlay1Exists) {
        filterComplex = `[0:v][1:v]overlay=format=yuv420[temp];[temp][2:v]overlay=${watermarkPosition}:format=yuv420[outv]`;
        await execAsync(`ffmpeg -i "${videoPath}" -i "${overlay1Path}" -i "${CONFIG.WATERMARK_PATH}" -filter_complex "${filterComplex}" -map "[outv]" -map 0:a -c:v libx264 -preset ${CONFIG.FFMPEG_PRESET} -threads ${CONFIG.FFMPEG_THREADS} -c:a copy "${outputPath}"`);
      } else if (overlay2Exists) {
        filterComplex = `[0:v][1:v]overlay=format=yuv420[temp];[temp][2:v]overlay=${watermarkPosition}:format=yuv420[outv]`;
        await execAsync(`ffmpeg -i "${videoPath}" -i "${overlay2Path}" -i "${CONFIG.WATERMARK_PATH}" -filter_complex "${filterComplex}" -map "[outv]" -map 0:a -c:v libx264 -preset ${CONFIG.FFMPEG_PRESET} -threads ${CONFIG.FFMPEG_THREADS} -c:a copy "${outputPath}"`);
      } else {
        // Only watermark
        filterComplex = `[0:v][1:v]overlay=${watermarkPosition}:format=yuv420[outv]`;
        await execAsync(`ffmpeg -i "${videoPath}" -i "${CONFIG.WATERMARK_PATH}" -filter_complex "${filterComplex}" -map "[outv]" -map 0:a -c:v libx264 -preset ${CONFIG.FFMPEG_PRESET} -threads ${CONFIG.FFMPEG_THREADS} -c:a copy "${outputPath}"`);
      }
    } else {
      // No watermark
      if (overlay1Exists && overlay2Exists) {
        filterComplex = `[0:v][1:v]overlay=format=yuv420[temp];[temp][2:v]overlay=format=yuv420[outv]`;
        await execAsync(`ffmpeg -i "${videoPath}" -i "${overlay1Path}" -i "${overlay2Path}" -filter_complex "${filterComplex}" -map "[outv]" -map 0:a -c:v libx264 -preset ${CONFIG.FFMPEG_PRESET} -threads ${CONFIG.FFMPEG_THREADS} -c:a copy "${outputPath}"`);
      } else if (overlay1Exists) {
        filterComplex = `[0:v][1:v]overlay=format=yuv420[outv]`;
        await execAsync(`ffmpeg -i "${videoPath}" -i "${overlay1Path}" -filter_complex "${filterComplex}" -map "[outv]" -map 0:a -c:v libx264 -preset ${CONFIG.FFMPEG_PRESET} -threads ${CONFIG.FFMPEG_THREADS} -c:a copy "${outputPath}"`);
      } else if (overlay2Exists) {
        filterComplex = `[0:v][1:v]overlay=format=yuv420[outv]`;
        await execAsync(`ffmpeg -i "${videoPath}" -i "${overlay2Path}" -filter_complex "${filterComplex}" -map "[outv]" -map 0:a -c:v libx264 -preset ${CONFIG.FFMPEG_PRESET} -threads ${CONFIG.FFMPEG_THREADS} -c:a copy "${outputPath}"`);
      } else {
        // No overlays or watermark, return original video
        console.warn("No overlays or watermark available. Skipping overlay step.");
        return videoPath;
      }
    }
    
    console.log(`Video with overlays saved to: ${outputPath}`);
    return outputPath;
  } catch (error) {
    console.error("Error adding overlays:", error);
    console.warn("Continuing with original video...");
    return videoPath; // Return original video if adding overlays fails
  }
}

// 10. ADD VOICEOVER AND BACKGROUND MUSIC
async function addAudioToVideo(videoPath, voiceoverPath, backgroundMusicPath) {
  console.log("Adding voiceover and background music...");
  
  // Check if audio files exist
  try {
    await fs.access(voiceoverPath);
    
    // Check if background music exists
    let musicExists = true;
    try {
      await fs.access(backgroundMusicPath);
    } catch (error) {
      console.warn(`Background music file not found: ${backgroundMusicPath}`);
      console.warn("Continuing with voiceover only.");
      musicExists = false;
    }
    
    const outputFileName = `with_audio_${Date.now()}.mp4`;
    const outputPath = path.join(CONFIG.OUTPUT_DIR, outputFileName);
    
    if (musicExists) {
      // Add both voiceover and background music
      const filterComplex = `[1:a]volume=${CONFIG.DEFAULT_VOICE_VOLUME}[a1];[2:a]volume=${CONFIG.DEFAULT_MUSIC_VOLUME}[a2];[a1][a2]amerge=inputs=2[aout]`;
      await execAsync(`ffmpeg -i "${videoPath}" -i "${voiceoverPath}" -i "${backgroundMusicPath}" -filter_complex "${filterComplex}" -map 0:v -map "[aout]" -c:v copy -c:a aac -strict experimental "${outputPath}"`);
    } else {
      // Add voiceover only
      const filterComplex = `[1:a]volume=${CONFIG.DEFAULT_VOICE_VOLUME}[aout]`;
      await execAsync(`ffmpeg -i "${videoPath}" -i "${voiceoverPath}" -filter_complex "${filterComplex}" -map 0:v -map "[aout]" -c:v copy -c:a aac -strict experimental "${outputPath}"`);
    }
    
    console.log(`Video with audio saved to: ${outputPath}`);
    return outputPath;
  } catch (error) {
    console.error("Error adding audio to video:", error);
    console.warn("Continuing with original video...");
    return videoPath; // Return original video if adding audio fails
  }
}

// 11. GENERATE SUBTITLES
async function generateSubtitles(audioPath) {
  console.log("Generating subtitles...");
  
  try {
    const audioFileName = path.basename(audioPath);
    const srtFileName = `${path.basename(audioPath, path.extname(audioPath))}.srt`;
    const srtPath = path.join(CONFIG.SUBTITLES_DIR, srtFileName);
    
    // Create subtitles directory if it doesn't exist
    await fs.mkdir(CONFIG.SUBTITLES_DIR, { recursive: true });
    
    // Use OpenAI's Whisper API to transcribe the audio
    const formData = new FormData();
    const audioFile = await fs.readFile(audioPath);
    formData.append('file', new Blob([audioFile]), audioFileName);
    formData.append('model', 'whisper-1');
    formData.append('response_format', 'srt');
    
    const response = await withRetry(() => fetch('https://api.openai.com/v1/audio/transcriptions', {
      method: 'POST',
      headers: {
        'Authorization': `Bearer ${CONFIG.OPENAI_API_KEY}`
      },
      body: formData
    }));
    
    if (!response.ok) {
      const errorText = await response.text();
      throw new Error(`OpenAI API error: ${response.status} ${errorText}`);
    }
    
    const srtContent = await response.text();
    await fs.writeFile(srtPath, srtContent);
    
    console.log(`Subtitles saved to: ${srtPath}`);
    return srtPath;
  } catch (error) {
    console.error("Error generating subtitles:", error);
    throw error;
  }
}

// 12. ADD SUBTITLES TO VIDEO
async function addSubtitlesToVideo(videoPath, subtitlesPath) {
  console.log("Adding subtitles to video...");
  
  try {
    // Check if subtitles file exists
    await fs.access(subtitlesPath);
    
    const outputFileName = `with_subtitles_${Date.now()}.mp4`;
    const outputPath = path.join(CONFIG.OUTPUT_DIR, outputFileName);
    
    await execAsync(`ffmpeg -i "${videoPath}" -vf "subtitles=${subtitlesPath}" -c:a copy "${outputPath}"`);
    
    console.log(`Video with subtitles saved to: ${outputPath}`);
    return outputPath;
  } catch (error) {
    console.error("Error adding subtitles to video:", error);
    console.warn("Continuing with original video...");
    return videoPath; // Return original video if adding subtitles fails
  }
}

// 13. ADD END SCREEN
async function addEndScreen(videoPath, endScreenTemplate, duration = CONFIG.END_SCREEN_DURATION) {
  console.log("Adding end screen...");
  
  if (!CONFIG.END_SCREEN_ENABLED) {
    console.log("End screen disabled, skipping...");
    return videoPath;
  }
  
  try {
    // Check if end screen template exists
    await fs.access(endScreenTemplate);
    
    const outputFileName = `with_endscreen_${Date.now()}.mp4`;
    const outputPath = path.join(CONFIG.OUTPUT_DIR, outputFileName);
    
    // Create temp directory if it doesn't exist
    await fs.mkdir(CONFIG.TEMP_DIR, { recursive: true });
    
    // Get video duration
    const { stdout: durationOutput } = await execAsync(`ffprobe -v error -show_entries format=duration -of default=noprint_wrappers=1:nokey=1 "${videoPath}"`);
    const videoDuration = parseFloat(durationOutput.trim());
    
    // Create end screen video
    const endScreenVideo = path.join(CONFIG.TEMP_DIR, `endscreen_${Date.now()}.mp4`);
    await execAsync(`ffmpeg -loop 1 -i "${endScreenTemplate}" -c:v libx264 -t ${duration} -pix_fmt yuv420p -vf "scale=${CONFIG.DEFAULT_RESOLUTION}" "${endScreenVideo}"`);
    
    // Concatenate main video with end screen
    const fileList = path.join(CONFIG.TEMP_DIR, 'endscreen_list.txt');
    const fileListContent = `file '${videoPath}'\nfile '${endScreenVideo}'`;
    await fs.writeFile(fileList, fileListContent);
    
    await execAsync(`ffmpeg -f concat -safe 0 -i "${fileList}" -c copy "${outputPath}"`);
    
    // Clean up
    await fs.unlink(fileList).catch(err => console.warn("Error deleting file list:", err));
    await fs.unlink(endScreenVideo).catch(err => console.warn("Error deleting end screen video:", err));
    
    console.log(`Video with end screen saved to: ${outputPath}`);
    return outputPath;
  } catch (error) {
    console.error("Error adding end screen:", error);
    console.warn("Continuing with original video...");
    return videoPath; // Return original video if adding end screen fails
  }
}

// 14. RENDER FINAL VIDEO
async function renderFinalVideo(videoPath) {
  console.log("Rendering final video...");
  
  const outputFileName = `final_${Date.now()}.mp4`;
  const outputPath = path.join(CONFIG.OUTPUT_DIR, outputFileName);
  
  try {
    // Ensure 2K resolution (2048x1152 for 16:9)
    await execAsync(`ffmpeg -i "${videoPath}" -vf "scale=2048:1152" -c:v libx264 -preset ${CONFIG.FFMPEG_PRESET} -threads ${CONFIG.FFMPEG_THREADS} -c:a copy "${outputPath}"`);
    
    console.log(`Final video rendered to: ${outputPath}`);
    return outputPath;
  } catch (error) {
    console.error("Error rendering final video:", error);
    console.warn("Continuing with original video...");
    return videoPath; // Return original video if rendering fails
  }
}

// 15. GENERATE THUMBNAIL
async function generateThumbnail(videoPath, videoTitle) {
  console.log("Generating thumbnail...");
  
  const thumbnailFileName = `thumbnail_${Date.now()}.jpg`;
  const thumbnailPath = path.join(CONFIG.THUMBNAILS_DIR, thumbnailFileName);
  
  try {
    // Create thumbnails directory if it doesn't exist
    await fs.mkdir(CONFIG.THUMBNAILS_DIR, { recursive: true });
    
    // Extract a frame from the middle of the video
    await execAsync(`ffmpeg -i "${videoPath}" -ss 00:00:30 -vframes 1 "${thumbnailPath}"`);
    
    // Generate A/B test variants if enabled
    if (CONFIG.ENABLE_AB_TESTING) {
      console.log(`Generating ${CONFIG.AB_TEST_VARIANTS} thumbnail variants for A/B testing...`);
      const thumbnailVariants = [];
      thumbnailVariants.push(thumbnailPath); // Add the original thumbnail
      
      // Generate additional variants
      for (let i = 1; i < CONFIG.AB_TEST_VARIANTS; i++) {
        const variantPath = await generateThumbnailVariant(videoPath, videoTitle, i);
        thumbnailVariants.push(variantPath);
      }
      
      console.log(`Generated ${thumbnailVariants.length} thumbnail variants for A/B testing`);
      return thumbnailVariants;
    }
    
    // Add text to the thumbnail using OpenAI's DALL-E
    const response = await withRetry(() => fetch('https://api.openai.com/v1/images/generations', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${CONFIG.OPENAI_API_KEY}`
      },
      body: JSON.stringify({
        model: "dall-e-3",
        prompt: `Create a YouTube thumbnail for a video titled "${videoTitle}". The thumbnail should be eye-catching, professional, and suitable for an educational video. Include the title text in an attractive font.`,
        n: 1,
        size: "1024x1024"
      })
    }));
    
    const data = await response.json();
    
    if (!data.data || !data.data[0] || !data.data[0].url) {
      console.warn("Could not generate AI thumbnail, using frame from video instead");
      return thumbnailPath;
    }
    
    // Download the generated image
    const imageUrl = data.data[0].url;
    const imageResponse = await withRetry(() => fetch(imageUrl));
    const buffer = await imageResponse.arrayBuffer();
    
    const aiThumbnailPath = path.join(CONFIG.THUMBNAILS_DIR, `ai_thumbnail_${Date.now()}.jpg`);
    await fs.writeFile(aiThumbnailPath, Buffer.from(buffer));
    
    console.log(`Thumbnail saved to: ${aiThumbnailPath}`);
    return aiThumbnailPath;
  } catch (error) {
    console.error("Error generating thumbnail:", error);
    // Return the frame thumbnail as fallback
    return thumbnailPath;
  }
}

// Helper function for A/B testing thumbnails
async function generateThumbnailVariant(videoPath, videoTitle, variantIndex) {
  console.log(`Generating thumbnail variant ${variantIndex}...`);
  
  const variantFileName = `thumbnail_variant_${variantIndex}_${Date.now()}.jpg`;
  const variantPath = path.join(CONFIG.THUMBNAILS_DIR, variantFileName);
  
  try {
    // Extract a different frame from the video
    const timeOffset = 15 * variantIndex; // Different frame for each variant
    await execAsync(`ffmpeg -i "${videoPath}" -ss 00:00:${timeOffset} -vframes 1 "${variantPath}"`);
    
    // Generate a different style thumbnail with DALL-E
    const variantPrompts = [
      `Create a YouTube thumbnail for "${videoTitle}". Use bright colors and bold text. Make it eye-catching and professional.`,
      `Design a minimalist YouTube thumbnail for "${videoTitle}". Use a clean layout with limited colors and elegant typography.`,
      `Create a dramatic YouTube thumbnail for "${videoTitle}". Use high contrast, dark background, and bright text that pops.`,
      `Design a YouTube thumbnail for "${videoTitle}" with a question-based title. Make viewers curious and want to click.`
    ];
    
    // Select a prompt based on variant index (cycle through if more variants than prompts)
    const promptIndex = (variantIndex - 1) % variantPrompts.length;
    
    const response = await withRetry(() => fetch('https://api.openai.com/v1/images/generations', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${CONFIG.OPENAI_API_KEY}`
      },
      body: JSON.stringify({
        model: "dall-e-3",
        prompt: variantPrompts[promptIndex],
        n: 1,
        size: "1024x1024"
      })
    }));
    
    const data = await response.json();
    
    if (!data.data || !data.data[0] || !data.data[0].url) {
      console.warn(`Could not generate AI thumbnail variant ${variantIndex}, using frame from video instead`);
      return variantPath;
    }
    
    // Download the generated image
    const imageUrl = data.data[0].url;
    const imageResponse = await withRetry(() => fetch(imageUrl));
    const buffer = await imageResponse.arrayBuffer();
    
    const aiVariantPath = path.join(CONFIG.THUMBNAILS_DIR, `ai_thumbnail_variant_${variantIndex}_${Date.now()}.jpg`);
    await fs.writeFile(aiVariantPath, Buffer.from(buffer));
    
    console.log(`Thumbnail variant ${variantIndex} saved to: ${aiVariantPath}`);
    return aiVariantPath;
  } catch (error) {
    console.error(`Error generating thumbnail variant ${variantIndex}:`, error);
    // Return the frame thumbnail as fallback
    return variantPath;
  }
}

// 16. GENERATE VIDEO DESCRIPTION
async function generateVideoDescription(scriptPath, videoTitle, contentResearch = null) {
  console.log("Generating video description...");
  
  try {
    // Read the first part of the script to get an idea of the content
    const scriptContent = await fs.readFile(scriptPath, 'utf-8');
    const scriptPreview = scriptContent.substring(0, 2000); // First 2000 characters
    
    let promptContent = `Create an SEO-optimized YouTube video description for a video titled "${videoTitle}".
            
    The video is based on this script preview:
    ${scriptPreview}
    
    Include:
    1. An engaging hook in the first 2-3 lines
    2. A brief overview of what viewers will learn
    3. 5-7 relevant timestamps (make these up based on the content)
    4. A call to action to like, comment, and subscribe
    5. Relevant hashtags (5-10)
    
    The description should be 1500-2000 characters long.`;
    
    // Add content research if available
    if (contentResearch) {
      promptContent += `\n\nIncorporate these keywords for SEO: ${contentResearch.keywords.join(', ')}`;
    }
    
    const response = await withRetry(() => fetch('https://api.openai.com/v1/chat/completions', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${CONFIG.OPENAI_API_KEY}`
      },
      body: JSON.stringify({
        model: "gpt-4o",
        messages: [
          {
            role: "system",
            content: "You are a YouTube content creator who writes engaging video descriptions that drive views and engagement."
          },
          {
            role: "user",
            content: promptContent
          }
        ],
        temperature: 0.7,
        max_tokens: 1000
      })
    }));
    
    const data = await response.json();
    
    if (!data.choices || !data.choices[0] || !data.choices[0].message) {
      throw new Error(`OpenAI API error: ${JSON.stringify(data)}`);
    }
    
    const description = data.choices[0].message.content;
    
    // Save description to file
    const descriptionFileName = `${videoTitle.replace(/\s+/g, '_')}_description.txt`;
    const descriptionPath = path.join(CONFIG.SCRIPTS_DIR, descriptionFileName);
    await fs.mkdir(path.dirname(descriptionPath), { recursive: true });
    await fs.writeFile(descriptionPath, description);
    
    console.log(`Video description saved to: ${descriptionPath}`);
    return description;
  } catch (error) {
    console.error("Error generating video description:", error);
    throw error;
  }
}

// 17. UPLOAD TO YOUTUBE
async function uploadToYoutube(videoPath, thumbnailPath, videoTitle, description, tags = CONFIG.YOUTUBE_TAGS) {
  console.log("Uploading video to YouTube...");
  
  try {
    // Set up YouTube API client
    const youtube = google.youtube('v3');
    const oauth2Client = new google.auth.OAuth2(
      process.env.YOUTUBE_CLIENT_ID,
      process.env.YOUTUBE_CLIENT_SECRET,
      'http://localhost:3000/oauth2callback'
    );
    
    // Check if we have tokens
    let tokens;
    try {
      tokens = JSON.parse(await fs.readFile('youtube_tokens.json', 'utf-8'));
      oauth2Client.setCredentials(tokens);
    } catch (error) {
      // Need to get new tokens
      const authUrl = oauth2Client.generateAuthUrl({
        access_type: 'offline',
        scope: ['https://www.googleapis.com/auth/youtube.upload']
      });
      
      console.log('Authorize this app by visiting this url:', authUrl);
      
      const rl = readline.createInterface({
        input: process.stdin,
        output: process.stdout
      });
      
      const code = await new Promise(resolve => {
        rl.question('Enter the code from that page here: ', (code) => {
          rl.close();
          resolve(code);
        });
      });
      
      const { tokens: newTokens } = await oauth2Client.getToken(code);
      await fs.writeFile('youtube_tokens.json', JSON.stringify(newTokens));
      oauth2Client.setCredentials(newTokens);
    }
    
    // Upload video
    const videoFileSize = (await fs.stat(videoPath)).size;
    const videoFileStream = fs.createReadStream(videoPath);
    
    const res = await youtube.videos.insert({
      auth: oauth2Client,
      part: 'snippet,status',
      requestBody: {
        snippet: {
          title: videoTitle,
          description: description,
          tags: tags,
          categoryId: CONFIG.YOUTUBE_CATEGORY_ID
        },
        status: {
          privacyStatus: CONFIG.YOUTUBE_PRIVACY_STATUS
        }
      },
      media: {
        body: videoFileStream
      }
    });
    
    const videoId = res.data.id;
    console.log(`Video uploaded to YouTube with ID: ${videoId}`);
    
    // Upload thumbnail
    if (Array.isArray(thumbnailPath) && CONFIG.ENABLE_AB_TESTING) {
      // For A/B testing, use the first thumbnail as the default
      await youtube.thumbnails.set({
        auth: oauth2Client,
        videoId: videoId,
        media: {
          body: fs.createReadStream(thumbnailPath[0])
        }
      });
      console.log(`Default thumbnail uploaded for video ID: ${videoId}`);
      
      // Store other thumbnails for later A/B testing
      const abTestDataPath = path.join(CONFIG.ANALYTICS_DIR, `${videoId}_ab_test_data.json`);
      await fs.mkdir(path.dirname(abTestDataPath), { recursive: true });
      await fs.writeFile(abTestDataPath, JSON.stringify({
        videoId,
        thumbnails: thumbnailPath,
        currentThumbnailIndex: 0,
        performanceData: []
      }));
      console.log(`Stored ${thumbnailPath.length} thumbnails for A/B testing`);
    } else {
      // Regular thumbnail upload
      await youtube.thumbnails.set({
        auth: oauth2Client,
        videoId: videoId,
        media: {
          body: fs.createReadStream(thumbnailPath)
        }
      });
      console.log(`Thumbnail uploaded for video ID: ${videoId}`);
    }
    
    // Add to playlist if specified
    if (process.env.YOUTUBE_PLAYLIST_ID) {
      await youtube.playlistItems.insert({
        auth: oauth2Client,
        part: 'snippet',
        requestBody: {
          snippet: {
            playlistId: process.env.YOUTUBE_PLAYLIST_ID,
            resourceId: {
              kind: 'youtube#video',
              videoId: videoId
            }
          }
        }
      });
      console.log(`Video added to playlist: ${process.env.YOUTUBE_PLAYLIST_ID}`);
    }
    
    return `https://www.youtube.com/watch?v=${videoId}`;
  } catch (error) {
    console.error("Error uploading to YouTube:", error);
    throw error;
  }
}

// 18. SHARE TO SOCIAL MEDIA
async function shareToSocialMedia(videoUrl, videoTitle, thumbnailPath) {
  console.log("Sharing to social media...");
  
  try {
    // Share to Twitter if enabled
    if (CONFIG.ENABLE_TWITTER_SHARING && process.env.TWITTER_API_KEY) {
      console.log("Sharing to Twitter...");
      
      const twitterClient = new TwitterApi({
        appKey: process.env.TWITTER_API_KEY,
        appSecret: process.env.TWITTER_API_SECRET,
        accessToken: process.env.TWITTER_ACCESS_TOKEN,
        accessSecret: process.env.TWITTER_ACCESS_SECRET
      });
      
      const tweetText = `🎬 New Video Alert! 🎬\n\n"${videoTitle}"\n\nCheck it out now: ${videoUrl}\n\n#YouTube #NewVideo #${videoTitle.replace(/\s+/g, '')}`;
      
      const tweet = await twitterClient.v2.tweet(tweetText);
      console.log(`Shared to Twitter: https://twitter.com/user/status/${tweet.data.id}`);
    }
    
    // Share to Facebook if enabled
    if (CONFIG.ENABLE_FACEBOOK_SHARING && process.env.FACEBOOK_ACCESS_TOKEN) {
      console.log("Sharing to Facebook...");
      
      const fbClient = new facebook({
        accessToken: process.env.FACEBOOK_ACCESS_TOKEN
      });
      
      const fbPost = await fbClient.api('/me/feed', 'POST', {
        message: `🎬 New Video Alert! 🎬\n\n"${videoTitle}"\n\nCheck it out now: ${videoUrl}`,
        link: videoUrl
      });
      
      console.log(`Shared to Facebook: https://facebook.com/${fbPost.id}`);
    }
    
    console.log("Social media sharing complete");
  } catch (error) {
    console.error("Error sharing to social media:", error);
    // Don't throw error, just log it
  }
}

// 19. TRACK ANALYTICS
async function setupAnalyticsTracking(videoId) {
  if (!CONFIG.ANALYTICS_ENABLED) {
    console.log("Analytics tracking disabled");
    return;
  }
  
  console.log(`Setting up analytics tracking for video ID: ${videoId}`);
  
  try {
    // Create analytics directory if it doesn't exist
    await fs.mkdir(CONFIG.ANALYTICS_DIR, { recursive: true });
    
    // Create a CSV file for tracking analytics
    const analyticsFile = path.join(CONFIG.ANALYTICS_DIR, `${videoId}_analytics.csv`);
    
    const csvWriter = createObjectCsvWriter({
      path: analyticsFile,
      header: [
        {id: 'date', title: 'Date'},
        {id: 'views', title: 'Views'},
        {id: 'likes', title: 'Likes'},
        {id: 'comments', title: 'Comments'},
        {id: 'watchTime', title: 'Watch Time (hours)'},
        {id: 'subscribers', title: 'New Subscribers'},
        {id: 'ctr', title: 'CTR (%)'},
        {id: 'avgViewDuration', title: 'Avg View Duration (%)'}
      ]
    });
    
    // Write initial row
    await csvWriter.writeRecords([{
      date: new Date().toISOString().split('T')[0],
      views: 0,
      likes: 0,
      comments: 0,
      watchTime: 0,
      subscribers: 0,
      ctr: 0,
      avgViewDuration: 0
    }]);
    
    console.log(`Analytics tracking set up for video ID: ${videoId}`);
    
    // Schedule analytics collection
    const intervalDays = CONFIG.ANALYTICS_INTERVAL_DAYS || 7;
    const cronSchedule = `0 0 */${intervalDays} * *`; // Run at midnight every X days
    
    cron.schedule(cronSchedule, async () => {
      console.log(`Collecting analytics for video ID: ${videoId}`);
      
      try {
        // Set up YouTube API client
        const youtube = google.youtube('v3');
        const oauth2Client = new google.auth.OAuth2(
          process.env.YOUTUBE_CLIENT_ID,
          process.env.YOUTUBE_CLIENT_SECRET,
          'http://localhost:3000/oauth2callback'
        );
        
        // Load tokens
        const tokens = JSON.parse(await fs.readFile('youtube_tokens.json', 'utf-8'));
        oauth2Client.setCredentials(tokens);
        
        // Get video statistics
        const videoStats = await youtube.videos.list({
          auth: oauth2Client,
          part: 'statistics',
          id: videoId
        });
        
        const stats = videoStats.data.items[0].statistics;
        
        // Get analytics data (this is simplified - actual YouTube Analytics API is more complex)
        // In a real implementation, you would use the YouTube Analytics API
        
        // Write to CSV
        await csvWriter.writeRecords([{
          date: new Date().toISOString().split('T')[0],
          views: stats.viewCount || 0,
          likes: stats.likeCount || 0,
          comments: stats.commentCount || 0,
          watchTime: 0, // Would come from Analytics API
          subscribers: 0, // Would come from Analytics API
          ctr: 0, // Would come from Analytics API
          avgViewDuration: 0 // Would come from Analytics API
        }]);
        
        console.log(`Analytics collected for video ID: ${videoId}`);
      } catch (error) {
        console.error(`Error collecting analytics for video ID: ${videoId}:`, error);
      }
    });
  } catch (error) {
    console.error("Error setting up analytics tracking:", error);
  }
}

// 20. MANAGE COMMENTS
async function setupCommentManagement(videoId) {
  if (!CONFIG.AUTO_COMMENT_REPLIES) {
    console.log("Automatic comment management disabled");
    return;
  }
  
  console.log(`Setting up comment management for video ID: ${videoId}`);
  
  try {
    // Schedule comment checking
    const intervalHours = CONFIG.COMMENT_CHECK_INTERVAL_HOURS || 12;
    const cronSchedule = `0 */${intervalHours} * * *`; // Run every X hours
    
    cron.schedule(cronSchedule, async () => {
      console.log(`Checking comments for video ID: ${videoId}`);
      
      try {
        // Set up YouTube API client
        const youtube = google.youtube('v3');
        const oauth2Client = new google.auth.OAuth2(
          process.env.YOUTUBE_CLIENT_ID,
          process.env.YOUTUBE_CLIENT_SECRET,
          'http://localhost:3000/oauth2callback'
        );
        
        // Load tokens
        const tokens = JSON.parse(await fs.readFile('youtube_tokens.json', 'utf-8'));
        oauth2Client.setCredentials(tokens);
        
        // Get comments
        const commentsResponse = await youtube.commentThreads.list({
          auth: oauth2Client,
          part: 'snippet',
          videoId: videoId,
          maxResults: 100
        });
        
        const comments = commentsResponse.data.items;
        
        // Process each comment
        for (const comment of comments) {
          const commentId = comment.id;
          const commentText = comment.snippet.topLevelComment.snippet.textDisplay;
          const authorDisplayName = comment.snippet.topLevelComment.snippet.authorDisplayName;
          
          // Check if we've already replied
          const repliesResponse = await youtube.comments.list({
            auth: oauth2Client,
            part: 'snippet',
            parentId: comment.snippet.topLevelComment.id,
            maxResults: 10
          });
          
          const myReplies = repliesResponse.data.items.filter(reply => 
            reply.snippet.authorChannelId.value === process.env.YOUTUBE_CHANNEL_ID
          );
          
          if (myReplies.length > 0) {
            // Already replied to this comment
            continue;
          }
          
          // Generate a reply using OpenAI
          const response = await withRetry(() => fetch('https://api.openai.com/v1/chat/completions', {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              'Authorization': `Bearer ${CONFIG.OPENAI_API_KEY}`
            },
            body: JSON.stringify({
              model: "gpt-4o",
              messages: [
                {
                  role: "system",
                  content: "You are a YouTube content creator responding to comments on your videos. Keep responses friendly, engaging, and under 200 characters."
                },
                {
                  role: "user",
                  content: `Generate a friendly reply to this YouTube comment from ${authorDisplayName}: "${commentText}"`
                }
              ],
              temperature: 0.7,
              max_tokens: 100
            })
          }));
          
          const data = await response.json();
          
          if (!data.choices || !data.choices[0] || !data.choices[0].message) {
            console.error(`OpenAI API error: ${JSON.stringify(data)}`);
            continue;
          }
          
          const replyText = data.choices[0].message.content;
          
          // Post the reply
          await youtube.comments.insert({
            auth: oauth2Client,
            part: 'snippet',
            requestBody: {
              snippet: {
                parentId: comment.snippet.topLevelComment.id,
                textOriginal: replyText
              }
            }
          });
          
          console.log(`Replied to comment from ${authorDisplayName}`);
          
          // Wait a bit to avoid rate limits
          await new Promise(resolve => setTimeout(resolve, 2000));
        }
        
        console.log(`Comment management completed for video ID: ${videoId}`);
      } catch (error) {
        console.error(`Error managing comments for video ID: ${videoId}:`, error);
      }
    });
  } catch (error) {
    console.error("Error setting up comment management:", error);
  }
}

// 21. BATCH PROCESSING
async function processBatchFromCSV(csvFilePath) {
  console.log(`Processing batch from CSV: ${csvFilePath}`);
  
  try {
    const csvContent = await fs.readFile(csvFilePath, 'utf-8');
    const rows = csvContent.split('\n').slice(1); // Skip header row
    
    for (const row of rows) {
      const [videoTitle, keyword, numberOfVideos, uploadToYT] = row.split(',');
      
      if (!videoTitle || !keyword) {
        console.warn(`Skipping invalid row: ${row}`);
        continue;
      }
      
      console.log(`Processing batch item: "${videoTitle}" with keyword "${keyword}"`);
      
      try {
        await createYoutubeVideo(
          videoTitle.trim(),
          keyword.trim(),
          parseInt(numberOfVideos || '5'),
          uploadToYT === 'true'
        );
        
        console.log(`Successfully processed batch item: "${videoTitle}"`);
      } catch (error) {
        console.error(`Error processing batch item "${videoTitle}":`, error);
      }
      
      // Wait between videos to avoid rate limits
      console.log("Waiting 5 minutes before processing next batch item...");
      await new Promise(resolve => setTimeout(resolve, 5 * 60 * 1000));
    }
    
    console.log("Batch processing complete");
  } catch (error) {
    console.error("Error processing batch:", error);
    throw error;
  }
}

// Main function to run the entire process
async function createYoutubeVideo(videoTitle, keyword, numberOfVideos = 5, uploadToYT = false) {
  const startTime = Date.now();
  const videoId = `video_${startTime}`;
  const logFile = await setupLogging();
  
  console.log(`Starting YouTube video creation process with ID: ${videoId}`);
  console.log(`Log file: ${logFile}`);
  
  try {
    // Validate environment variables
    validateEnvironment();
    
    // Check if FFmpeg is installed
    if (!await checkFFmpeg()) {
      process.exit(1);
    }
    
    // Create directories
    await createDirectories();
    
    // Check for required files
    await checkRequiredFiles();
    
    // 0. Research content (new step)
    const contentResearch = await researchContent(videoTitle);
    
    // 1. Generate script
    const scriptPath = await generateScript(videoTitle, contentResearch);
    
    // 2. Generate voiceover
    const voiceoverPath = await generateVoiceover(scriptPath);
    
    // 3. Download videos
    const downloadedVideos = await downloadVideos(keyword, numberOfVideos);
    
    // 4. Process media
    const processedVideos = await processMedia(downloadedVideos);
    
    // 5. Apply zoom effect (optional)
    const zoomedVideos = await applyZoomEffect(processedVideos);
    
    // 6. Add SFX to transition
    // You need to provide paths to your transition and SFX files
    const transitionPath = path.join(CONFIG.TRANSITIONS_DIR, "transition.mp4");
    const sfxPath = path.join(CONFIG.TRANSITIONS_DIR, "transition_sfx.mp3");
    const transitionWithSfx = await addSfxToTransition(transitionPath, sfxPath);
    
    // 7. Concatenate videos with transitions
    const concatenatedVideo = await concatenateVideosWithTransition(zoomedVideos, transitionWithSfx);
    
    // 8. Apply color grading
    // You need to provide a path to your LUT file
    const lutPath = path.join(CONFIG.OVERLAYS_DIR, "cinematic.cube");
    const colorGradedVideo = await applyColorGrading(concatenatedVideo, lutPath);
    
    // 9. Add overlays and watermark
    // You need to provide paths to your overlay files
    const overlay1Path = path.join(CONFIG.OVERLAYS_DIR, "8mm.mov");
    const overlay2Path = path.join(CONFIG.OVERLAYS_DIR, "film_grain.mp4");
    const videoWithOverlays = await addOverlays(colorGradedVideo, overlay1Path, overlay2Path);
    
    // 10. Add voiceover and background music
    // You need to provide a path to your background music file
    const backgroundMusicPath = path.join(CONFIG.MUSIC_DIR, "background_music.mp3");
    const videoWithAudio = await addAudioToVideo(videoWithOverlays, voiceoverPath, backgroundMusicPath);
    
    // 11. Generate subtitles
    const subtitlesPath = await generateSubtitles(voiceoverPath);
    
    // 12. Add subtitles to video
    const videoWithSubtitles = await addSubtitlesToVideo(videoWithAudio, subtitlesPath);
    
    // 13. Add end screen
    const videoWithEndScreen = CONFIG.END_SCREEN_ENABLED ? await addEndScreen(videoWithSubtitles, CONFIG.END_SCREEN_TEMPLATE) : videoWithSubtitles;
    
    // 14. Render final video
    const finalVideo = await renderFinalVideo(videoWithEndScreen);
    
    // 15. Generate thumbnail
    const thumbnailPath = await generateThumbnail(finalVideo, videoTitle);
    
    // 16. Generate video description
    const description = await generateVideoDescription(scriptPath, videoTitle, contentResearch);
    
    // 17. Upload to YouTube (optional)
    let youtubeUrl = null;
    if (uploadToYT) {
      youtubeUrl = await uploadToYoutube(finalVideo, thumbnailPath, videoTitle, description);
      console.log(`Video uploaded to YouTube: ${youtubeUrl}`);
      
      // 18. Share to social media
      await shareToSocialMedia(youtubeUrl, videoTitle, thumbnailPath);
      
      // 19. Track analytics
      await setupAnalyticsTracking(youtubeUrl.split("watch?v=")[1]);
      
      // 20. Manage comments
      await setupCommentManagement(youtubeUrl.split("watch?v=")[1]);
    }
    
    const endTime = Date.now();
    const duration = (endTime - startTime) / 1000;
    console.log("==============================================");
    console.log("YouTube video creation completed successfully!");
    console.log(`Final video: ${finalVideo}`);
    if (youtubeUrl) {
      console.log(`YouTube URL: ${youtubeUrl}`);
    }
    console.log(`Total duration: ${duration} seconds`);
    console.log("==============================================");
    
    // Cleanup old files
    await cleanupOldFiles();
    
    return {
      finalVideo,
      thumbnailPath,
      description,
      youtubeUrl
    };
  } catch (error) {
    console.error("Error creating YouTube video:", error);
    throw error;
  }
}

// Scheduling function
async function scheduleUpload() {
  console.log("Setting up scheduled video uploads...");
  
  cron.schedule(CONFIG.UPLOAD_SCHEDULE, async () => {
    console.log("Scheduled video upload triggered...");
    
    try {
      // Load video details from a queue (e.g., a database or CSV file)
      // For simplicity, let's assume we have a function to get the next video
      const nextVideo = await getNextVideoFromQueue();
      
      if (!nextVideo) {
        console.log("No videos in the queue to upload.");
        return;
      }
      
      const { videoTitle, keyword, numberOfVideos } = nextVideo;
      
      // Create and upload the video
      await createYoutubeVideo(videoTitle, keyword, numberOfVideos, true);
      
      // Remove the video from the queue
      await markVideoAsUploaded(nextVideo);
      
      console.log("Scheduled video upload complete.");
    } catch (error) {
      console.error("Error during scheduled video upload:", error);
    }
  });
  
  console.log(`Video uploads scheduled according to: ${CONFIG.UPLOAD_SCHEDULE}`);
}

// Example function to get the next video from a queue (replace with your actual implementation)
async function getNextVideoFromQueue() {
  // This is a placeholder - replace with your actual logic
  return {
    videoTitle: "Example Scheduled Video",
    keyword: "example topic",
    numberOfVideos: 3
  };
}

// Example function to mark a video as uploaded (replace with your actual implementation)
async function markVideoAsUploaded(video) {
  // This is a placeholder - replace with your actual logic
  console.log(`Marked video "${video.videoTitle}" as uploaded.`);
}

// Example usage
async function main() {
  try {
    const videoTitle = process.argv[2] || "How to Connect with the Universe";
    const keyword = process.argv[3] || "universe cosmos space";
    const numberOfVideos = parseInt(process.argv[4]) || 5;
    const uploadToYT = process.argv[5] === "upload";
    const batchCsvPath = process.argv[6];
    
    console.log(`Creating YouTube video: "${videoTitle}"`);
    console.log(`Searching for videos with keyword: "${keyword}"`);
    console.log(`Number of videos to download: ${numberOfVideos}`);
    console.log(`Upload to YouTube: ${uploadToYT}`);
    
    // Check if batch processing is requested
    if (batchCsvPath) {
      await processBatchFromCSV(batchCsvPath);
    } else {
      await createYoutubeVideo(videoTitle, keyword, numberOfVideos, uploadToYT);
    }
    
    // Schedule uploads if enabled
    if (process.env.ENABLE_SCHEDULING === "true") {
      scheduleUpload();
    }
  } catch (error) {
    console.error("Error in main function:", error);
  }
}

// Run the main function
main();