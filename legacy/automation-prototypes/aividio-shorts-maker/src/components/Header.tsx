import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Menu, X, Video } from "lucide-react";

const Header = () => {
  const [isMenuOpen, setIsMenuOpen] = useState(false);

  return (
    <header className="fixed top-0 w-full z-50 bg-background/80 backdrop-blur-lg border-b border-white/10">
      <div className="container mx-auto px-4">
        <div className="flex items-center justify-between h-16">
          {/* Logo */}
          <div className="flex items-center gap-2">
            <div className="p-2 bg-gradient-primary rounded-lg">
              <Video className="h-6 w-6 text-white" />
            </div>
            <span className="text-xl font-bold bg-gradient-to-r from-white to-primary-glow bg-clip-text text-transparent">
              AIVidio
            </span>
          </div>

          {/* Desktop Navigation */}
          <nav className="hidden md:flex items-center space-x-8">
            <a href="#features" className="text-muted-foreground hover:text-white transition-colors">
              Features
            </a>
            <a href="#pricing" className="text-muted-foreground hover:text-white transition-colors">
              Pricing
            </a>
            <a href="#examples" className="text-muted-foreground hover:text-white transition-colors">
              Examples
            </a>
            <a href="#support" className="text-muted-foreground hover:text-white transition-colors">
              Support
            </a>
          </nav>

          {/* Desktop Buttons */}
          <div className="hidden md:flex items-center space-x-4">
            <Button variant="outline" className="border-white/20 hover:bg-white/10">
              Sign In
            </Button>
            <Button className="bg-gradient-primary hover:shadow-glow">
              Get Started
            </Button>
          </div>

          {/* Mobile Menu Button */}
          <button
            className="md:hidden p-2"
            onClick={() => setIsMenuOpen(!isMenuOpen)}
          >
            {isMenuOpen ? <X className="h-6 w-6" /> : <Menu className="h-6 w-6" />}
          </button>
        </div>

        {/* Mobile Menu */}
        {isMenuOpen && (
          <div className="md:hidden py-4 border-t border-white/10">
            <nav className="flex flex-col space-y-4">
              <a href="#features" className="text-muted-foreground hover:text-white transition-colors">
                Features
              </a>
              <a href="#pricing" className="text-muted-foreground hover:text-white transition-colors">
                Pricing
              </a>
              <a href="#examples" className="text-muted-foreground hover:text-white transition-colors">
                Examples
              </a>
              <a href="#support" className="text-muted-foreground hover:text-white transition-colors">
                Support
              </a>
              <div className="flex flex-col space-y-2 pt-4">
                <Button variant="outline" className="border-white/20 hover:bg-white/10">
                  Sign In
                </Button>
                <Button className="bg-gradient-primary hover:shadow-glow">
                  Get Started
                </Button>
              </div>
            </nav>
          </div>
        )}
      </div>
    </header>
  );
};

export default Header;