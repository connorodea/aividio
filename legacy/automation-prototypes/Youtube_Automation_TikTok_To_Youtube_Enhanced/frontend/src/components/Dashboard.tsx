import React, { useState, useEffect } from 'react';
import { Job, apiService, Video } from '../services/api';
import { useWebSocket, WebSocketMessage } from '../hooks/useWebSocket';
import { CreateJobForm } from './CreateJobForm';
import { JobCard } from './JobCard';
import { VideoGallery } from './VideoGallery';

export const Dashboard: React.FC = () => {
  const [jobs, setJobs] = useState<Job[]>([]);
  const [selectedSongVideos, setSelectedSongVideos] = useState<{ songName: string; videos: Video[] } | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const { isConnected, lastMessage } = useWebSocket();

  const loadJobs = async () => {
    try {
      setIsLoading(true);
      const response = await apiService.listJobs();
      setJobs(response.jobs.sort((a, b) => 
        new Date(b.created_at).getTime() - new Date(a.created_at).getTime()
      ));
      setError(null);
    } catch (err) {
      setError('Failed to load jobs');
      console.error('Failed to load jobs:', err);
    } finally {
      setIsLoading(false);
    }
  };

  useEffect(() => {
    loadJobs();
  }, []);

  useEffect(() => {
    if (lastMessage) {
      handleWebSocketMessage(lastMessage);
    }
  }, [lastMessage]);

  const handleWebSocketMessage = (message: WebSocketMessage) => {
    if (message.job_id) {
      setJobs(prevJobs => 
        prevJobs.map(job => 
          job.job_id === message.job_id 
            ? {
                ...job,
                stage: message.stage || job.stage,
                progress: message.progress !== undefined ? message.progress : job.progress,
                message: message.message || job.message,
                status: message.type === 'job_complete' ? 'completed' : 
                        message.type === 'job_error' ? 'failed' : job.status,
                error: message.error || job.error,
                completed_at: (message.type === 'job_complete' || message.type === 'job_error') 
                  ? new Date().toISOString() : job.completed_at,
              }
            : job
        )
      );
    }
  };

  const handleJobCreated = (jobId: string) => {
    // Refresh jobs to get the new job
    loadJobs();
  };

  const handleCancelJob = async (jobId: string) => {
    try {
      await apiService.cancelJob(jobId);
      loadJobs();
    } catch (err) {
      console.error('Failed to cancel job:', err);
      alert('Failed to cancel job');
    }
  };

  const handleViewVideos = async (songName: string) => {
    try {
      const response = await apiService.getVideos(songName);
      setSelectedSongVideos({ songName, videos: response.videos });
    } catch (err) {
      console.error('Failed to load videos:', err);
      alert('Failed to load videos');
    }
  };

  const runningJobs = jobs.filter(job => job.status === 'running' || job.status === 'queued');
  const completedJobs = jobs.filter(job => job.status === 'completed');
  const failedJobs = jobs.filter(job => job.status === 'failed');

  if (selectedSongVideos) {
    return (
      <VideoGallery 
        songName={selectedSongVideos.songName}
        videos={selectedSongVideos.videos}
        onBack={() => setSelectedSongVideos(null)}
      />
    );
  }

  return (
    <div className="min-h-screen bg-gray-50 p-6">
      <div className="max-w-6xl mx-auto">
        <header className="mb-8">
          <h1 className="text-3xl font-bold text-gray-900 mb-2">YouTube Automation Dashboard</h1>
          <div className="flex items-center gap-4 text-sm">
            <div className={`flex items-center gap-2 ${isConnected ? 'text-green-600' : 'text-red-600'}`}>
              <div className={`w-2 h-2 rounded-full ${isConnected ? 'bg-green-500' : 'bg-red-500'}`}></div>
              {isConnected ? 'Connected' : 'Disconnected'}
            </div>
            <div className="text-gray-600">
              {jobs.length} total jobs | {runningJobs.length} running | {completedJobs.length} completed
            </div>
          </div>
        </header>

        <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
          <div className="lg:col-span-1">
            <CreateJobForm onJobCreated={handleJobCreated} />
          </div>

          <div className="lg:col-span-2">
            {error && (
              <div className="mb-4 p-4 bg-red-50 border border-red-200 rounded-md">
                <p className="text-red-700">{error}</p>
                <button 
                  onClick={loadJobs}
                  className="mt-2 text-sm text-red-600 hover:text-red-800 underline"
                >
                  Retry
                </button>
              </div>
            )}

            {isLoading ? (
              <div className="text-center py-8">
                <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-blue-600 mx-auto"></div>
                <p className="mt-2 text-gray-600">Loading jobs...</p>
              </div>
            ) : (
              <div className="space-y-6">
                {runningJobs.length > 0 && (
                  <section>
                    <h2 className="text-lg font-semibold text-gray-900 mb-3">Active Jobs</h2>
                    <div className="space-y-3">
                      {runningJobs.map(job => (
                        <JobCard 
                          key={job.job_id} 
                          job={job} 
                          onCancel={handleCancelJob}
                        />
                      ))}
                    </div>
                  </section>
                )}

                {completedJobs.length > 0 && (
                  <section>
                    <h2 className="text-lg font-semibold text-gray-900 mb-3">Completed Jobs</h2>
                    <div className="space-y-3">
                      {completedJobs.slice(0, 5).map(job => (
                        <JobCard 
                          key={job.job_id} 
                          job={job} 
                          onViewVideos={handleViewVideos}
                        />
                      ))}
                    </div>
                    {completedJobs.length > 5 && (
                      <p className="text-sm text-gray-500 mt-2">
                        Showing 5 of {completedJobs.length} completed jobs
                      </p>
                    )}
                  </section>
                )}

                {failedJobs.length > 0 && (
                  <section>
                    <h2 className="text-lg font-semibold text-gray-900 mb-3">Failed Jobs</h2>
                    <div className="space-y-3">
                      {failedJobs.slice(0, 3).map(job => (
                        <JobCard key={job.job_id} job={job} />
                      ))}
                    </div>
                  </section>
                )}

                {jobs.length === 0 && (
                  <div className="text-center py-8">
                    <p className="text-gray-600">No jobs yet. Create your first compilation!</p>
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
};