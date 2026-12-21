import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Progress } from "@/components/ui/progress";
import { Loader2, Wand2, Download, Play } from "lucide-react";
import { toast } from "sonner";

const VideoGenerator = () => {
  const [topic, setTopic] = useState("");
  const [isGenerating, setIsGenerating] = useState(false);
  const [progress, setProgress] = useState(0);
  const [currentStep, setCurrentStep] = useState("");
  const [generatedVideo, setGeneratedVideo] = useState<string | null>(null);
  const [instructions, setInstructions] = useState("");

  const steps = [
    "Generating script with AI...",
    "Creating visual concepts...", 
    "Generating images...",
    "Converting to video clips...",
    "Creating voiceover...",
    "Combining everything..."
  ];

  const simulateGeneration = async () => {
    if (!topic.trim()) {
      toast.error("Please enter a topic for your video");
      return;
    }

    setIsGenerating(true);
    setProgress(0);
    setGeneratedVideo(null);

    for (let i = 0; i < steps.length; i++) {
      setCurrentStep(steps[i]);
      
      // Simulate API calls with realistic timing
      const stepDuration = i === 3 ? 15000 : i === 5 ? 10000 : 5000;
      const startTime = Date.now();
      
      while (Date.now() - startTime < stepDuration) {
        await new Promise(resolve => setTimeout(resolve, 100));
        const elapsed = Date.now() - startTime;
        const stepProgress = (elapsed / stepDuration) * (100 / steps.length);
        setProgress((i * (100 / steps.length)) + stepProgress);
      }
    }

    setProgress(100);
    setCurrentStep("Video generated successfully!");
    setGeneratedVideo("demo-video.mp4");
    setIsGenerating(false);
    toast.success("Your AI video is ready!");
  };

  return (
    <section className="py-20 px-4">
      <div className="container mx-auto max-w-4xl">
        <div className="text-center mb-12">
          <h2 className="text-4xl font-bold mb-4 bg-gradient-to-r from-white to-primary-glow bg-clip-text text-transparent">
            Create Your AI Video
          </h2>
          <p className="text-muted-foreground text-lg">
            Just enter a topic and watch AI create an engaging video for you
          </p>
        </div>

        <Card className="bg-gradient-card backdrop-blur-glass border-white/10 shadow-card">
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <Wand2 className="h-5 w-5 text-primary-glow" />
              Video Generator
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-6">
            <div>
              <label className="text-sm font-medium mb-2 block">Video Topic</label>
              <Input
                placeholder="e.g., 'The future of artificial intelligence', 'Top 5 productivity tips', 'How to cook pasta'"
                value={topic}
                onChange={(e) => setTopic(e.target.value)}
                className="bg-background/50 border-white/20"
                disabled={isGenerating}
              />
            </div>

            <div>
              <label className="text-sm font-medium mb-2 block">Additional Instructions (Optional)</label>
              <Textarea
                placeholder="Any specific requirements, style preferences, or target audience details..."
                value={instructions}
                onChange={(e) => setInstructions(e.target.value)}
                className="bg-background/50 border-white/20 min-h-[100px]"
                disabled={isGenerating}
              />
            </div>

            {isGenerating && (
              <div className="space-y-4">
                <div className="flex items-center gap-2">
                  <Loader2 className="h-4 w-4 animate-spin text-primary-glow" />
                  <span className="text-sm">{currentStep}</span>
                </div>
                <Progress value={progress} className="w-full" />
                <div className="text-sm text-muted-foreground text-center">
                  {Math.round(progress)}% complete
                </div>
              </div>
            )}

            {generatedVideo && !isGenerating && (
              <div className="space-y-4 p-6 bg-gradient-primary/10 rounded-lg border border-primary/20">
                <div className="text-center">
                  <div className="text-green-400 mb-2">✅ Video Generated Successfully!</div>
                  <div className="flex gap-4 justify-center">
                    <Button variant="outline" className="border-white/20 hover:bg-white/10">
                      <Play className="mr-2 h-4 w-4" />
                      Preview
                    </Button>
                    <Button className="bg-gradient-primary hover:shadow-glow">
                      <Download className="mr-2 h-4 w-4" />
                      Download
                    </Button>
                  </div>
                </div>
              </div>
            )}

            <Button 
              onClick={simulateGeneration}
              disabled={isGenerating || !topic.trim()}
              className="w-full bg-gradient-primary hover:shadow-glow transition-all duration-300 py-6"
              size="lg"
            >
              {isGenerating ? (
                <>
                  <Loader2 className="mr-2 h-5 w-5 animate-spin" />
                  Generating Video...
                </>
              ) : (
                <>
                  <Wand2 className="mr-2 h-5 w-5" />
                  Generate AI Video
                </>
              )}
            </Button>
          </CardContent>
        </Card>
      </div>
    </section>
  );
};

export default VideoGenerator;