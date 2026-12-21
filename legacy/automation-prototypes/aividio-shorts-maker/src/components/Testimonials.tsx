import { Card, CardContent } from "@/components/ui/card";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { Badge } from "@/components/ui/badge";
import { Star, Quote } from "lucide-react";

interface Testimonial {
  id: string;
  name: string;
  role: string;
  company: string;
  avatar: string;
  content: string;
  rating: number;
  videoCount: number;
  category: string;
}

const Testimonials = () => {
  const testimonials: Testimonial[] = [
    {
      id: "1",
      name: "Sarah Chen",
      role: "Content Creator",
      company: "TechReview",
      avatar: "https://images.unsplash.com/photo-1494790108755-2616b612b47c?w=100&h=100&fit=crop&crop=face",
      content: "AIVidio revolutionized my content creation process. I can now produce high-quality shorts in minutes instead of hours. The AI-generated scripts are incredibly engaging!",
      rating: 5,
      videoCount: 47,
      category: "Creator"
    },
    {
      id: "2", 
      name: "Marcus Rodriguez",
      role: "Marketing Director",
      company: "StartupHub",
      avatar: "https://images.unsplash.com/photo-1507003211169-0a1dd7228f2d?w=100&h=100&fit=crop&crop=face",
      content: "Our social media engagement increased by 300% after switching to AIVidio. The videos are professional, on-brand, and generate incredible reach.",
      rating: 5,
      videoCount: 89,
      category: "Business"
    },
    {
      id: "3",
      name: "Elena Vasquez",
      role: "Freelance Designer",
      company: "Creative Studio",
      avatar: "https://images.unsplash.com/photo-1438761681033-6461ffad8d80?w=100&h=100&fit=crop&crop=face", 
      content: "As someone with no video editing experience, AIVidio made it possible for me to create stunning promotional videos for my clients. It's like having a video team in my pocket.",
      rating: 5,
      videoCount: 23,
      category: "Freelancer"
    },
    {
      id: "4",
      name: "David Kim",
      role: "Educator",
      company: "Online Academy",
      avatar: "https://images.unsplash.com/photo-1472099645785-5658abf4ff4e?w=100&h=100&fit=crop&crop=face",
      content: "I use AIVidio to create educational content for my students. The platform helps me break down complex topics into digestible, engaging video formats.",
      rating: 5,
      videoCount: 156,
      category: "Education"
    },
    {
      id: "5",
      name: "Lisa Thompson",
      role: "Social Media Manager",
      company: "FoodBrand Co.",
      avatar: "https://images.unsplash.com/photo-1489424731084-a5d8b219a5bb?w=100&h=100&fit=crop&crop=face",
      content: "The consistency and quality of videos AIVidio produces is amazing. Our food content has never looked better, and the automated voiceovers are incredibly natural.",
      rating: 5,
      videoCount: 78,
      category: "Business"
    },
    {
      id: "6",
      name: "Alex Johnson",
      role: "YouTuber",
      company: "TechTalks",
      avatar: "https://images.unsplash.com/photo-1500648767791-00dcc994a43e?w=100&h=100&fit=crop&crop=face",
      content: "AIVidio helps me maintain a consistent posting schedule. When I'm short on time, I can quickly generate quality shorts that keep my audience engaged between main videos.",
      rating: 5,
      videoCount: 34,
      category: "Creator"
    }
  ];

  const renderStars = (rating: number) => {
    return Array.from({ length: 5 }, (_, i) => (
      <Star
        key={i}
        className={`h-4 w-4 ${
          i < rating ? "text-yellow-400 fill-current" : "text-gray-600"
        }`}
      />
    ));
  };

  return (
    <section className="py-20 px-4">
      <div className="container mx-auto max-w-6xl">
        <div className="text-center mb-12">
          <h2 className="text-4xl font-bold mb-4 bg-gradient-to-r from-white to-primary-glow bg-clip-text text-transparent">
            Loved by Creators Worldwide
          </h2>
          <p className="text-muted-foreground text-lg">
            See what our community says about transforming their content creation
          </p>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-6">
          {testimonials.map((testimonial) => (
            <Card key={testimonial.id} className="bg-gradient-card backdrop-blur-glass border-white/10 shadow-card hover:shadow-glow transition-all duration-300">
              <CardContent className="p-6">
                <div className="flex items-start gap-4 mb-4">
                  <Quote className="h-6 w-6 text-primary-glow flex-shrink-0 mt-1" />
                  <p className="text-white text-sm leading-relaxed">
                    {testimonial.content}
                  </p>
                </div>
                
                <div className="flex items-center gap-1 mb-4">
                  {renderStars(testimonial.rating)}
                </div>

                <div className="flex items-center justify-between">
                  <div className="flex items-center gap-3">
                    <Avatar className="h-10 w-10">
                      <AvatarImage src={testimonial.avatar} alt={testimonial.name} />
                      <AvatarFallback>{testimonial.name.split(' ').map(n => n[0]).join('')}</AvatarFallback>
                    </Avatar>
                    <div>
                      <div className="font-semibold text-white text-sm">{testimonial.name}</div>
                      <div className="text-muted-foreground text-xs">
                        {testimonial.role} at {testimonial.company}
                      </div>
                    </div>
                  </div>
                  
                  <div className="text-right">
                    <Badge variant="outline" className="border-primary/30 text-primary-glow text-xs">
                      {testimonial.category}
                    </Badge>
                    <div className="text-muted-foreground text-xs mt-1">
                      {testimonial.videoCount} videos created
                    </div>
                  </div>
                </div>
              </CardContent>
            </Card>
          ))}
        </div>

        <div className="text-center mt-12">
          <div className="inline-flex items-center gap-2 bg-gradient-card backdrop-blur-glass border border-white/10 rounded-full px-6 py-3">
            <div className="flex -space-x-2">
              {testimonials.slice(0, 4).map((testimonial) => (
                <Avatar key={testimonial.id} className="h-8 w-8 border-2 border-background">
                  <AvatarImage src={testimonial.avatar} alt={testimonial.name} />
                  <AvatarFallback className="text-xs">{testimonial.name.split(' ').map(n => n[0]).join('')}</AvatarFallback>
                </Avatar>
              ))}
            </div>
            <span className="text-muted-foreground text-sm">
              Join 50,000+ creators using AIVidio
            </span>
          </div>
        </div>
      </div>
    </section>
  );
};

export default Testimonials;