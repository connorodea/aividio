const API_BASE_URL = '';

export interface Job {
  job_id: string;
  song_name: string;
  status: 'queued' | 'running' | 'completed' | 'failed' | 'cancelled';
  progress: number;
  stage: string;
  message: string;
  created_at: string;
  completed_at?: string;
  error?: string;
  settings: Record<string, any>;
}

export interface JobRequest {
  song_name: string;
  settings?: Record<string, any>;
}

export interface Video {
  filename: string;
  path: string;
  size: number;
}

class ApiService {
  async createJob(jobRequest: JobRequest): Promise<{ job_id: string; message: string }> {
    const response = await fetch(`${API_BASE_URL}/api/jobs`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(jobRequest),
    });
    
    if (!response.ok) {
      throw new Error(`HTTP error! status: ${response.status}`);
    }
    
    return response.json();
  }

  async getJob(jobId: string): Promise<Job> {
    const response = await fetch(`${API_BASE_URL}/api/jobs/${jobId}`);
    
    if (!response.ok) {
      throw new Error(`HTTP error! status: ${response.status}`);
    }
    
    return response.json();
  }

  async listJobs(): Promise<{ jobs: Job[] }> {
    const response = await fetch(`${API_BASE_URL}/api/jobs`);
    
    if (!response.ok) {
      throw new Error(`HTTP error! status: ${response.status}`);
    }
    
    return response.json();
  }

  async cancelJob(jobId: string): Promise<{ message: string }> {
    const response = await fetch(`${API_BASE_URL}/api/jobs/${jobId}`, {
      method: 'DELETE',
    });
    
    if (!response.ok) {
      throw new Error(`HTTP error! status: ${response.status}`);
    }
    
    return response.json();
  }

  async getUsedSongs(): Promise<{ used_songs: string[] }> {
    const response = await fetch(`${API_BASE_URL}/api/songs/used`);
    
    if (!response.ok) {
      throw new Error(`HTTP error! status: ${response.status}`);
    }
    
    return response.json();
  }

  async getAvailableSongs(): Promise<{ available_songs: string[] }> {
    const response = await fetch(`${API_BASE_URL}/api/songs/available`);
    
    if (!response.ok) {
      throw new Error(`HTTP error! status: ${response.status}`);
    }
    
    return response.json();
  }

  async getVideos(songName: string): Promise<{ videos: Video[] }> {
    const response = await fetch(`${API_BASE_URL}/api/videos/${encodeURIComponent(songName)}`);
    
    if (!response.ok) {
      throw new Error(`HTTP error! status: ${response.status}`);
    }
    
    return response.json();
  }

  createWebSocket(): WebSocket {
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    return new WebSocket(`${protocol}//${window.location.host}/ws`);
  }
}

export const apiService = new ApiService();