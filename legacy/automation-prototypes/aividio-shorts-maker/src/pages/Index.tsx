import Header from "@/components/Header";
import Hero from "@/components/Hero";
import VideoGenerator from "@/components/VideoGenerator";
import VideoGallery from "@/components/VideoGallery";
import Features from "@/components/Features";
import Testimonials from "@/components/Testimonials";
import Pricing from "@/components/Pricing";
import Footer from "@/components/Footer";

const Index = () => {
  return (
    <div className="min-h-screen bg-background">
      <Header />
      <Hero />
      <Features />
      <VideoGenerator />
      <VideoGallery />
      <Testimonials />
      <Pricing />
      <Footer />
    </div>
  );
};

export default Index;
