import React from 'react';
import { Job } from '../services/api';

interface JobCardProps {
  job: Job;
  onCancel?: (jobId: string) => void;
  onViewVideos?: (songName: string) => void;
}

const getStatusColor = (status: Job['status']) => {
  switch (status) {
    case 'queued':
      return 'bg-yellow-100 text-yellow-800';
    case 'running':
      return 'bg-blue-100 text-blue-800';
    case 'completed':
      return 'bg-green-100 text-green-800';
    case 'failed':
      return 'bg-red-100 text-red-800';
    case 'cancelled':
      return 'bg-gray-100 text-gray-800';
    default:
      return 'bg-gray-100 text-gray-800';
  }
};

export const JobCard: React.FC<JobCardProps> = ({ job, onCancel, onViewVideos }) => {
  const formatDate = (dateString: string) => {
    return new Date(dateString).toLocaleString();
  };

  return (
    <div className="bg-white rounded-lg shadow-md p-6 border border-gray-200">
      <div className="flex justify-between items-start mb-4">
        <div>
          <h3 className="text-lg font-semibold text-gray-900">{job.song_name}</h3>
          <p className="text-sm text-gray-500">Created: {formatDate(job.created_at)}</p>
        </div>
        <span className={`px-2 py-1 rounded-full text-xs font-medium ${getStatusColor(job.status)}`}>
          {job.status.charAt(0).toUpperCase() + job.status.slice(1)}
        </span>
      </div>

      <div className="mb-4">
        <div className="flex justify-between text-sm text-gray-600 mb-1">
          <span>{job.stage}</span>
          <span>{job.progress}%</span>
        </div>
        <div className="w-full bg-gray-200 rounded-full h-2">
          <div
            className={`h-2 rounded-full transition-all duration-300 ${
              job.status === 'failed' ? 'bg-red-500' : 
              job.status === 'completed' ? 'bg-green-500' : 'bg-blue-500'
            }`}
            style={{ width: `${job.progress}%` }}
          ></div>
        </div>
        {job.message && (
          <p className="text-sm text-gray-600 mt-2">{job.message}</p>
        )}
        {job.error && (
          <p className="text-sm text-red-600 mt-2">Error: {job.error}</p>
        )}
      </div>

      <div className="flex gap-2">
        {job.status === 'completed' && onViewVideos && (
          <button
            onClick={() => onViewVideos(job.song_name)}
            className="px-4 py-2 text-sm bg-green-600 text-white rounded-md hover:bg-green-700 transition-colors"
          >
            View Videos
          </button>
        )}
        {(job.status === 'queued' || job.status === 'running') && onCancel && (
          <button
            onClick={() => onCancel(job.job_id)}
            className="px-4 py-2 text-sm bg-red-600 text-white rounded-md hover:bg-red-700 transition-colors"
          >
            Cancel
          </button>
        )}
        {job.completed_at && (
          <span className="text-xs text-gray-500 self-center">
            Completed: {formatDate(job.completed_at)}
          </span>
        )}
      </div>
    </div>
  );
};