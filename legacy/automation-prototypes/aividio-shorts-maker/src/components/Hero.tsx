import { Button } from "@/components/ui/button";
import { ArrowRight, Play } from "lucide-react";

const Hero = () => {
  return (
    <section className="relative min-h-screen flex items-center justify-center bg-gradient-hero overflow-hidden">
      {/* Animated background elements */}
      <div className="absolute inset-0 overflow-hidden">
        <div className="absolute top-1/4 left-1/4 w-96 h-96 bg-primary/20 rounded-full blur-3xl animate-float"></div>
        <div className="absolute bottom-1/4 right-1/4 w-80 h-80 bg-primary-glow/20 rounded-full blur-3xl animate-float" style={{ animationDelay: '1s' }}></div>
      </div>
      
      <div className="container relative z-10 mx-auto px-4 text-center">
        <div className="animate-slide-up">
          <h1 className="text-5xl md:text-7xl font-bold mb-6 bg-gradient-to-r from-white to-primary-glow bg-clip-text text-transparent">
            Create AI Videos
            <br />
            <span className="text-primary-glow">In Seconds</span>
          </h1>
          
          <p className="text-xl md:text-2xl text-muted-foreground mb-8 max-w-3xl mx-auto">
            Transform any topic into engaging YouTube Shorts with AI-generated scripts, 
            visuals, and voiceovers. No editing skills required.
          </p>
          
          <div className="flex flex-col sm:flex-row gap-4 justify-center items-center mb-12">
            <Button 
              size="lg" 
              className="bg-gradient-primary hover:shadow-glow transition-all duration-300 group px-8 py-6 text-lg"
            >
              Start Creating
              <ArrowRight className="ml-2 h-5 w-5 group-hover:translate-x-1 transition-transform" />
            </Button>
            
            <Button 
              variant="outline" 
              size="lg"
              className="border-white/20 hover:bg-white/10 px-8 py-6 text-lg"
            >
              <Play className="mr-2 h-5 w-5" />
              Watch Demo
            </Button>
          </div>
          
          <div className="grid grid-cols-1 md:grid-cols-3 gap-8 mt-16">
            <div className="bg-gradient-card backdrop-blur-glass border border-white/10 rounded-2xl p-6 shadow-card">
              <div className="text-3xl font-bold text-primary-glow mb-2">30s</div>
              <div className="text-muted-foreground">Average generation time</div>
            </div>
            
            <div className="bg-gradient-card backdrop-blur-glass border border-white/10 rounded-2xl p-6 shadow-card">
              <div className="text-3xl font-bold text-primary-glow mb-2">10K+</div>
              <div className="text-muted-foreground">Videos created daily</div>
            </div>
            
            <div className="bg-gradient-card backdrop-blur-glass border border-white/10 rounded-2xl p-6 shadow-card">
              <div className="text-3xl font-bold text-primary-glow mb-2">4.9★</div>
              <div className="text-muted-foreground">User satisfaction</div>
            </div>
          </div>
        </div>
      </div>
    </section>
  );
};

export default Hero;