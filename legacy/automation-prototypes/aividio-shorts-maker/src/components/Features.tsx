import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Bot, Zap, Video, Mic, Image, Clock } from "lucide-react";

const Features = () => {
  const features = [
    {
      icon: Bot,
      title: "AI Script Generation",
      description: "Advanced AI creates engaging scripts tailored to your topic and audience."
    },
    {
      icon: Image,
      title: "Visual Creation",
      description: "Generate stunning visuals and images that perfectly match your content."
    },
    {
      icon: Video,
      title: "Video Production",
      description: "Transform static images into dynamic video clips with smooth animations."
    },
    {
      icon: Mic,
      title: "AI Voiceover",
      description: "Professional-quality narration with natural-sounding AI voices."
    },
    {
      icon: Zap,
      title: "Lightning Fast",
      description: "Generate complete videos in under 30 seconds with our optimized pipeline."
    },
    {
      icon: Clock,
      title: "24/7 Available",
      description: "Create videos anytime, anywhere. No waiting for human editors."
    }
  ];

  return (
    <section className="py-20 px-4">
      <div className="container mx-auto">
        <div className="text-center mb-16">
          <h2 className="text-4xl font-bold mb-4 bg-gradient-to-r from-white to-primary-glow bg-clip-text text-transparent">
            Powerful AI Features
          </h2>
          <p className="text-muted-foreground text-lg max-w-2xl mx-auto">
            Everything you need to create professional videos, powered by cutting-edge AI technology
          </p>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-8">
          {features.map((feature, index) => (
            <Card 
              key={index}
              className="bg-gradient-card backdrop-blur-glass border-white/10 shadow-card hover:shadow-glow transition-all duration-300 group"
            >
              <CardHeader>
                <div className="flex items-center gap-3">
                  <div className="p-2 bg-gradient-primary rounded-lg group-hover:animate-pulse-glow">
                    <feature.icon className="h-6 w-6 text-white" />
                  </div>
                  <CardTitle className="text-lg">{feature.title}</CardTitle>
                </div>
              </CardHeader>
              <CardContent>
                <p className="text-muted-foreground">{feature.description}</p>
              </CardContent>
            </Card>
          ))}
        </div>
      </div>
    </section>
  );
};

export default Features;