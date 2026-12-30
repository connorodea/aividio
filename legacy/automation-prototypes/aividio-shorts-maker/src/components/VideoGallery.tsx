import { useState } from "react";
import { Card, CardContent } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Play, Download, Eye, Heart, Share2 } from "lucide-react";

interface VideoItem {
  id: string;
  title: string;
  topic: string;
  thumbnail: string;
  duration: string;
  views: number;
  likes: number;
  createdAt: string;
  category: string;
}

const VideoGallery = () => {
  const [selectedCategory, setSelectedCategory] = useState("all");
  
  const mockVideos: VideoItem[] = [
    {
      id: "1",
      title: "The Future of AI Technology",
      topic: "Artificial Intelligence trends",
      thumbnail: "https://images.unsplash.com/photo-1677442136019-21780ecad995?w=400&h=300&fit=crop",
      duration: "0:45",
      views: 12500,
      likes: 856,
      createdAt: "2 hours ago",
      category: "tech"
    },
    {
      id: "2", 
      title: "5 Morning Productivity Hacks",
      topic: "Productivity tips for entrepreneurs",
      thumbnail: "https://images.unsplash.com/photo-1506784926709-22f1ec395907?w=400&h=300&fit=crop",
      duration: "0:38",
      views: 8900,
      likes: 623,
      createdAt: "5 hours ago",
      category: "lifestyle"
    },
    {
      id: "3",
      title: "Perfect Pasta in 10 Minutes", 
      topic: "Quick cooking tutorial",
      thumbnail: "https://images.unsplash.com/photo-1551892374-ecf8bb6b6d8b?w=400&h=300&fit=crop",
      duration: "0:52",
      views: 15600,
      likes: 1200,
      createdAt: "1 day ago",
      category: "food"
    },
    {
      id: "4",
      title: "Mindfulness in Digital Age",
      topic: "Mental health and technology balance",
      thumbnail: "https://images.unsplash.com/photo-1506905925346-21bda4d32df4?w=400&h=300&fit=crop",
      duration: "0:41",
      views: 6700,
      likes: 445,
      createdAt: "2 days ago",
      category: "wellness"
    }
  ];

  const categories = [
    { id: "all", label: "All Videos" },
    { id: "tech", label: "Technology" },
    { id: "lifestyle", label: "Lifestyle" },
    { id: "food", label: "Food & Cooking" },
    { id: "wellness", label: "Wellness" }
  ];

  const filteredVideos = selectedCategory === "all" 
    ? mockVideos 
    : mockVideos.filter(video => video.category === selectedCategory);

  const formatViews = (views: number) => {
    if (views >= 1000000) return `${(views / 1000000).toFixed(1)}M`;
    if (views >= 1000) return `${(views / 1000).toFixed(1)}K`;
    return views.toString();
  };

  return (
    <section className="py-20 px-4">
      <div className="container mx-auto max-w-6xl">
        <div className="text-center mb-12">
          <h2 className="text-4xl font-bold mb-4 bg-gradient-to-r from-white to-primary-glow bg-clip-text text-transparent">
            Recent AI Videos
          </h2>
          <p className="text-muted-foreground text-lg">
            Explore videos created by our community
          </p>
        </div>

        {/* Category Filter */}
        <div className="flex flex-wrap gap-2 justify-center mb-8">
          {categories.map((category) => (
            <Button
              key={category.id}
              variant={selectedCategory === category.id ? "default" : "outline"}
              size="sm"
              onClick={() => setSelectedCategory(category.id)}
              className={
                selectedCategory === category.id
                  ? "bg-gradient-primary hover:shadow-glow"
                  : "border-white/20 hover:bg-white/10"
              }
            >
              {category.label}
            </Button>
          ))}
        </div>

        {/* Video Grid */}
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 gap-6">
          {filteredVideos.map((video) => (
            <Card key={video.id} className="bg-gradient-card backdrop-blur-glass border-white/10 shadow-card group hover:shadow-glow transition-all duration-300 overflow-hidden">
              <div className="relative">
                <img 
                  src={video.thumbnail} 
                  alt={video.title}
                  className="w-full h-40 object-cover group-hover:scale-105 transition-transform duration-300"
                />
                <div className="absolute inset-0 bg-black/40 opacity-0 group-hover:opacity-100 transition-opacity duration-300 flex items-center justify-center">
                  <Button size="sm" className="bg-white/20 hover:bg-white/30 backdrop-blur-sm">
                    <Play className="h-4 w-4" />
                  </Button>
                </div>
                <Badge className="absolute top-2 right-2 bg-black/60 text-white border-0">
                  {video.duration}
                </Badge>
              </div>
              
              <CardContent className="p-4">
                <h3 className="font-semibold text-sm mb-2 line-clamp-2 text-white">
                  {video.title}
                </h3>
                <p className="text-xs text-muted-foreground mb-3 line-clamp-1">
                  {video.topic}
                </p>
                
                <div className="flex items-center justify-between text-xs text-muted-foreground mb-3">
                  <div className="flex items-center gap-4">
                    <div className="flex items-center gap-1">
                      <Eye className="h-3 w-3" />
                      {formatViews(video.views)}
                    </div>
                    <div className="flex items-center gap-1">
                      <Heart className="h-3 w-3" />
                      {formatViews(video.likes)}
                    </div>
                  </div>
                  <span>{video.createdAt}</span>
                </div>

                <div className="flex gap-1">
                  <Button size="sm" variant="outline" className="flex-1 border-white/20 hover:bg-white/10 text-xs">
                    <Play className="h-3 w-3 mr-1" />
                    Watch
                  </Button>
                  <Button size="sm" variant="outline" className="border-white/20 hover:bg-white/10">
                    <Share2 className="h-3 w-3" />
                  </Button>
                  <Button size="sm" variant="outline" className="border-white/20 hover:bg-white/10">
                    <Download className="h-3 w-3" />
                  </Button>
                </div>
              </CardContent>
            </Card>
          ))}
        </div>

        <div className="text-center mt-12">
          <Button variant="outline" className="border-white/20 hover:bg-white/10">
            Load More Videos
          </Button>
        </div>
      </div>
    </section>
  );
};

export default VideoGallery;