import React, { useState, useEffect } from 'react';
import { apiService, JobRequest } from '../services/api';

interface CreateJobFormProps {
  onJobCreated: (jobId: string) => void;
}

export const CreateJobForm: React.FC<CreateJobFormProps> = ({ onJobCreated }) => {
  const [songName, setSongName] = useState('');
  const [isLoading, setIsLoading] = useState(false);
  const [availableSongs, setAvailableSongs] = useState<string[]>([]);
  const [usedSongs, setUsedSongs] = useState<string[]>([]);
  const [showSuggestions, setShowSuggestions] = useState(false);

  useEffect(() => {
    const loadSongs = async () => {
      try {
        const [available, used] = await Promise.all([
          apiService.getAvailableSongs(),
          apiService.getUsedSongs(),
        ]);
        setAvailableSongs(available.available_songs);
        setUsedSongs(used.used_songs);
      } catch (error) {
        console.error('Failed to load songs:', error);
      }
    };

    loadSongs();
  }, []);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!songName.trim()) return;

    setIsLoading(true);
    try {
      const jobRequest: JobRequest = {
        song_name: songName.trim(),
        settings: {},
      };
      
      const response = await apiService.createJob(jobRequest);
      onJobCreated(response.job_id);
      setSongName('');
      setShowSuggestions(false);
    } catch (error) {
      console.error('Failed to create job:', error);
      alert('Failed to create job. Please try again.');
    } finally {
      setIsLoading(false);
    }
  };

  const filteredSuggestions = availableSongs.filter(song =>
    song.toLowerCase().includes(songName.toLowerCase()) &&
    !usedSongs.includes(song)
  );

  const handleSuggestionClick = (suggestion: string) => {
    setSongName(suggestion);
    setShowSuggestions(false);
  };

  return (
    <div className="bg-white rounded-lg shadow-md p-6 border border-gray-200">
      <h2 className="text-xl font-semibold text-gray-900 mb-4">Create New Compilation</h2>
      
      <form onSubmit={handleSubmit} className="space-y-4">
        <div className="relative">
          <label htmlFor="songName" className="block text-sm font-medium text-gray-700 mb-2">
            Song Name
          </label>
          <input
            type="text"
            id="songName"
            value={songName}
            onChange={(e) => {
              setSongName(e.target.value);
              setShowSuggestions(e.target.value.length > 0);
            }}
            onFocus={() => setShowSuggestions(songName.length > 0)}
            onBlur={() => setTimeout(() => setShowSuggestions(false), 200)}
            placeholder="Enter song name..."
            className="w-full px-3 py-2 border border-gray-300 rounded-md shadow-sm focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent"
            required
          />
          
          {showSuggestions && filteredSuggestions.length > 0 && (
            <div className="absolute z-10 w-full mt-1 bg-white border border-gray-300 rounded-md shadow-lg max-h-48 overflow-y-auto">
              {filteredSuggestions.slice(0, 10).map((suggestion, index) => (
                <button
                  key={index}
                  type="button"
                  onClick={() => handleSuggestionClick(suggestion)}
                  className="w-full px-3 py-2 text-left hover:bg-gray-100 focus:bg-gray-100 focus:outline-none"
                >
                  {suggestion}
                  {usedSongs.includes(suggestion) && (
                    <span className="text-xs text-gray-500 ml-2">(Used)</span>
                  )}
                </button>
              ))}
            </div>
          )}
        </div>

        <div className="flex gap-4 text-sm text-gray-600">
          <div>
            <span className="font-medium">Available songs:</span> {availableSongs.length}
          </div>
          <div>
            <span className="font-medium">Used songs:</span> {usedSongs.length}
          </div>
        </div>

        <button
          type="submit"
          disabled={isLoading || !songName.trim()}
          className={`w-full py-2 px-4 rounded-md font-medium transition-colors ${
            isLoading || !songName.trim()
              ? 'bg-gray-300 text-gray-500 cursor-not-allowed'
              : 'bg-blue-600 text-white hover:bg-blue-700 focus:outline-none focus:ring-2 focus:ring-blue-500'
          }`}
        >
          {isLoading ? 'Creating...' : 'Create Compilation'}
        </button>
      </form>

      {usedSongs.includes(songName.trim()) && songName.trim() && (
        <div className="mt-4 p-3 bg-yellow-50 border border-yellow-200 rounded-md">
          <p className="text-sm text-yellow-700">
            ⚠️ This song has already been used. You can still create a compilation, but it may generate similar content.
          </p>
        </div>
      )}
    </div>
  );
};