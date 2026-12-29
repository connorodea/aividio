import * as fs from 'fs';
import * as path from 'path';
import { request } from 'undici';
import { getOpenAIClient } from '../openai-client';
import type { TikTokVideo } from '@tiktok-intel/shared';

export interface ThumbnailAnalysis {
  videoId: string;
  thumbnailPath: string;
  hasText: boolean;
  textContent: string[];
  hasFace: boolean;
  faceCount: number;
  hasProduct: boolean;
  productDescription: string;
  visualStyle: string;
  colorPalette: string[];
  compositionNotes: string;
  attentionGrabScore: number; // 1-10
  adCreativeInsight: string;
  model: string;
  analyzedAt: string;
}

const VISION_TOOL = {
  name: 'save_thumbnail_analysis',
  description: 'Save the visual analysis of a TikTok video thumbnail',
  input_schema: {
    type: 'object' as const,
    properties: {
      hasText: { type: 'boolean' as const, description: 'Whether text overlays are visible' },
      textContent: { type: 'array' as const, items: { type: 'string' as const }, description: 'Any readable text in the image' },
      hasFace: { type: 'boolean' as const, description: 'Whether a human face is visible' },
      faceCount: { type: 'number' as const, description: 'Number of faces visible' },
      hasProduct: { type: 'boolean' as const, description: 'Whether a product is visible' },
      productDescription: { type: 'string' as const, description: 'Description of any product shown' },
      visualStyle: {
        type: 'string' as const,
        enum: ['talking_head', 'screen_recording', 'lifestyle', 'before_after', 'text_heavy', 'product_showcase', 'meme', 'cinematic', 'raw_ugc', 'other'],
        description: 'The visual style/format of the thumbnail',
      },
      colorPalette: { type: 'array' as const, items: { type: 'string' as const }, description: 'Dominant colors (3-5 color names)' },
      compositionNotes: { type: 'string' as const, description: 'Brief notes on visual composition and framing' },
      attentionGrabScore: { type: 'number' as const, description: 'How attention-grabbing is this thumbnail (1-10)' },
      adCreativeInsight: { type: 'string' as const, description: 'One actionable insight for ad creative based on this visual' },
    },
    required: ['hasText', 'textContent', 'hasFace', 'faceCount', 'hasProduct', 'productDescription', 'visualStyle', 'colorPalette', 'compositionNotes', 'attentionGrabScore', 'adCreativeInsight'],
  },
};

/**
 * Download a video thumbnail to the local data directory.
 */
export async function downloadThumbnail(
  video: TikTokVideo,
  dataDir: string
): Promise<string | null> {
  const url = video.thumbnailUrl;
  if (!url) return null;

  const dir = path.join(dataDir, 'media', 'thumbnails');
  fs.mkdirSync(dir, { recursive: true });

  const ext = url.includes('.webp') ? '.webp' : url.includes('.png') ? '.png' : '.jpg';
  const filePath = path.join(dir, `${video.id}${ext}`);

  // Skip if already downloaded
  if (fs.existsSync(filePath)) return filePath;

  try {
    const { statusCode, body } = await request(url, {
      headers: { 'User-Agent': 'Mozilla/5.0' },
    } as any);

    if (statusCode !== 200) return null;

    const chunks: Buffer[] = [];
    for await (const chunk of body) {
      chunks.push(Buffer.from(chunk));
    }
    fs.writeFileSync(filePath, Buffer.concat(chunks));
    return filePath;
  } catch {
    return null;
  }
}

/**
 * Analyze a thumbnail image using GPT-4o vision.
 */
export async function analyzeThumbnail(
  video: TikTokVideo,
  thumbnailPath: string,
  options: { apiKey: string; model?: string }
): Promise<ThumbnailAnalysis> {
  const openai = getOpenAIClient(options.apiKey);
  const imageData = fs.readFileSync(thumbnailPath);
  const base64 = imageData.toString('base64');
  const mimeType = thumbnailPath.endsWith('.png') ? 'image/png' : thumbnailPath.endsWith('.webp') ? 'image/webp' : 'image/jpeg';

  const response = await openai.chat.completions.create({
    model: options.model || 'gpt-4o',
    max_tokens: 1024,
    messages: [
      {
        role: 'system',
        content: 'You are a TikTok ad creative visual analyst. Analyze thumbnails for patterns that drive engagement and ad performance.',
      },
      {
        role: 'user',
        content: [
          {
            type: 'text',
            text: `Analyze this TikTok video thumbnail/cover image. The video has ${video.views} views and ${video.likes} likes by @${video.author.username}. Description: "${video.description.slice(0, 150)}"`,
          },
          {
            type: 'image_url',
            image_url: { url: `data:${mimeType};base64,${base64}`, detail: 'low' },
          },
        ],
      },
    ],
    tools: [{ type: 'function', function: { name: VISION_TOOL.name, description: VISION_TOOL.description, parameters: VISION_TOOL.input_schema } }],
    tool_choice: { type: 'function', function: { name: VISION_TOOL.name } },
  });

  const message = response.choices[0]?.message;
  if (!message?.tool_calls?.[0]) {
    throw new Error('GPT-4o vision did not return expected analysis');
  }

  const result = JSON.parse(message.tool_calls[0].function.arguments);

  return {
    videoId: video.id,
    thumbnailPath,
    hasText: result.hasText,
    textContent: result.textContent || [],
    hasFace: result.hasFace,
    faceCount: result.faceCount || 0,
    hasProduct: result.hasProduct,
    productDescription: result.productDescription || '',
    visualStyle: result.visualStyle,
    colorPalette: result.colorPalette || [],
    compositionNotes: result.compositionNotes || '',
    attentionGrabScore: Math.max(1, Math.min(10, result.attentionGrabScore)),
    adCreativeInsight: result.adCreativeInsight || '',
    model: options.model || 'gpt-4o',
    analyzedAt: new Date().toISOString(),
  };
}

/**
 * Batch download thumbnails for multiple videos.
 */
export async function downloadThumbnails(
  videos: TikTokVideo[],
  dataDir: string,
  onProgress?: (done: number, total: number) => void
): Promise<Map<string, string>> {
  const results = new Map<string, string>();
  for (let i = 0; i < videos.length; i++) {
    const filePath = await downloadThumbnail(videos[i], dataDir);
    if (filePath) results.set(videos[i].id, filePath);
    onProgress?.(i + 1, videos.length);
  }
  return results;
}
