import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Badge } from "@/components/ui/badge"
import { CheckCircle, Play, Star, ArrowRight } from "lucide-react"
import Link from "next/link"
import Image from "next/image"

export default function HomePage() {
  return (
    <div className="min-h-screen bg-gradient-to-br from-purple-50 via-white to-blue-50">
      {/* Header */}
      <header className="border-b bg-white/80 backdrop-blur-sm sticky top-0 z-50">
        <div className="container mx-auto px-4 py-4 flex items-center justify-between">
          <div className="flex items-center space-x-2">
            <div className="w-8 h-8 bg-gradient-to-r from-purple-600 to-blue-600 rounded-lg flex items-center justify-center">
              <Play className="w-4 h-4 text-white" />
            </div>
            <span className="text-xl font-bold bg-gradient-to-r from-purple-600 to-blue-600 bg-clip-text text-transparent">
              AiVidio
            </span>
          </div>
          <nav className="hidden md:flex items-center space-x-8">
            <Link href="#features" className="text-gray-600 hover:text-gray-900">
              Features
            </Link>
            <Link href="#use-cases" className="text-gray-600 hover:text-gray-900">
              Use Cases
            </Link>
            <Link href="#pricing" className="text-gray-600 hover:text-gray-900">
              Pricing
            </Link>
            <Link href="/login" className="text-gray-600 hover:text-gray-900">
              Login
            </Link>
            <Button asChild className="bg-gradient-to-r from-purple-600 to-blue-600">
              <Link href="/signup">Try AiVidio Now</Link>
            </Button>
          </nav>
        </div>
      </header>

      {/* Hero Section */}
      <section className="py-20 px-4">
        <div className="container mx-auto text-center max-w-4xl">
          <div className="flex items-center justify-center mb-4">
            <div className="flex text-yellow-400 mr-2">
              {[...Array(5)].map((_, i) => (
                <Star key={i} className="w-4 h-4 fill-current" />
              ))}
            </div>
            <span className="text-sm text-gray-600 font-medium">3.2M+ users worldwide</span>
          </div>

          <h1 className="text-5xl md:text-6xl font-bold mb-6 bg-gradient-to-r from-purple-600 via-blue-600 to-indigo-600 bg-clip-text text-transparent">
            Generate viral-ready clips
            <br />
            in seconds
          </h1>
          <p className="text-xl text-gray-600 mb-8 leading-relaxed max-w-2xl mx-auto">
            Your all-in-one tool for creating AI voiceovers, engaging subtitles, viral content formats, and more. Beat
            the competition with superior features.
          </p>

          <Button
            size="lg"
            className="bg-gradient-to-r from-purple-600 to-blue-600 hover:from-purple-700 hover:to-blue-700 text-lg px-8 py-4 mb-12"
            asChild
          >
            <Link href="/signup">Start Creating Today</Link>
          </Button>

          {/* Hero Image */}
          <div className="relative">
            <div className="bg-gradient-to-r from-purple-600 to-blue-600 rounded-2xl p-1">
              <div className="bg-white rounded-xl p-4">
                <Image
                  src="/placeholder.svg?height=400&width=800"
                  alt="AiVidio Dashboard"
                  width={800}
                  height={400}
                  className="rounded-lg shadow-2xl"
                />
              </div>
            </div>
          </div>
        </div>
      </section>

      {/* Features Grid */}
      <section id="features" className="py-20 px-4 bg-white">
        <div className="container mx-auto">
          <div className="grid md:grid-cols-2 lg:grid-cols-3 gap-8 max-w-6xl mx-auto">
            {/* Fake Text Videos */}
            <Card className="border-0 shadow-lg hover:shadow-xl transition-all duration-300 group">
              <CardContent className="p-6">
                <div className="mb-4">
                  <Image
                    src="/placeholder.svg?height=200&width=300"
                    alt="Fake Text Videos"
                    width={300}
                    height={200}
                    className="rounded-lg w-full object-cover"
                  />
                </div>
                <h3 className="text-xl font-bold mb-2">Fake Text Videos</h3>
                <p className="text-gray-600 mb-4">
                  Create engaging text conversation videos that go viral. Perfect for storytelling and entertainment
                  content.
                </p>
                <Badge className="bg-purple-100 text-purple-700">Most Popular</Badge>
              </CardContent>
            </Card>

            {/* AI Voiceovers */}
            <Card className="border-0 shadow-lg hover:shadow-xl transition-all duration-300 group">
              <CardContent className="p-6">
                <div className="mb-4">
                  <Image
                    src="/placeholder.svg?height=200&width=300"
                    alt="AI Voiceovers"
                    width={300}
                    height={200}
                    className="rounded-lg w-full object-cover"
                  />
                </div>
                <h3 className="text-xl font-bold mb-2">Generate AI Voiceovers</h3>
                <p className="text-gray-600 mb-4">
                  Premium AI voices in 40+ languages. More natural and diverse than competitors.
                </p>
                <Badge className="bg-green-100 text-green-700">40+ Languages</Badge>
              </CardContent>
            </Card>

            {/* Reddit Story Videos */}
            <Card className="border-0 shadow-lg hover:shadow-xl transition-all duration-300 group">
              <CardContent className="p-6">
                <div className="mb-4">
                  <Image
                    src="/placeholder.svg?height=200&width=300"
                    alt="Reddit Story Videos"
                    width={300}
                    height={200}
                    className="rounded-lg w-full object-cover"
                  />
                </div>
                <h3 className="text-xl font-bold mb-2">Reddit Story Videos</h3>
                <p className="text-gray-600 mb-4">
                  Auto-generate viral Reddit story videos with gaming backgrounds and engaging visuals.
                </p>
                <Badge className="bg-orange-100 text-orange-700">Auto-Generate</Badge>
              </CardContent>
            </Card>

            {/* Split-Screen Videos */}
            <Card className="border-0 shadow-lg hover:shadow-xl transition-all duration-300 group">
              <CardContent className="p-6">
                <div className="mb-4">
                  <Image
                    src="/placeholder.svg?height=200&width=300"
                    alt="Split-Screen Videos"
                    width={300}
                    height={200}
                    className="rounded-lg w-full object-cover"
                  />
                </div>
                <h3 className="text-xl font-bold mb-2">Split-Screen Videos</h3>
                <p className="text-gray-600 mb-4">
                  Combine your content with engaging gameplay footage for maximum retention.
                </p>
                <Badge className="bg-blue-100 text-blue-700">High Retention</Badge>
              </CardContent>
            </Card>

            {/* Advanced Audio Tools */}
            <Card className="border-0 shadow-lg hover:shadow-xl transition-all duration-300 group">
              <CardContent className="p-6">
                <div className="mb-4">
                  <Image
                    src="/placeholder.svg?height=200&width=300"
                    alt="Audio Tools"
                    width={300}
                    height={200}
                    className="rounded-lg w-full object-cover"
                  />
                </div>
                <h3 className="text-xl font-bold mb-2">Advanced Audio Tools</h3>
                <p className="text-gray-600 mb-4">
                  AI vocal remover, background music remover, and audio enhancement tools.
                </p>
                <Badge className="bg-pink-100 text-pink-700">AI-Powered</Badge>
              </CardContent>
            </Card>

            {/* Viral Templates */}
            <Card className="border-0 shadow-lg hover:shadow-xl transition-all duration-300 group">
              <CardContent className="p-6">
                <div className="mb-4">
                  <Image
                    src="/placeholder.svg?height=200&width=300"
                    alt="Viral Templates"
                    width={300}
                    height={200}
                    className="rounded-lg w-full object-cover"
                  />
                </div>
                <h3 className="text-xl font-bold mb-2">500+ Viral Templates</h3>
                <p className="text-gray-600 mb-4">
                  Pre-made templates for trending formats. Updated weekly with new viral trends.
                </p>
                <Badge className="bg-indigo-100 text-indigo-700">500+ Templates</Badge>
              </CardContent>
            </Card>
          </div>
        </div>
      </section>

      {/* Comparison Section */}
      <section className="py-20 px-4 bg-gray-50">
        <div className="container mx-auto max-w-4xl">
          <div className="text-center mb-12">
            <h2 className="text-4xl font-bold mb-4">Why Choose AiVidio Over Crayo?</h2>
            <p className="text-xl text-gray-600">We offer everything they do, plus exclusive features</p>
          </div>

          <div className="bg-white rounded-2xl shadow-xl overflow-hidden">
            <div className="grid md:grid-cols-3 text-center">
              <div className="p-6 border-r">
                <h3 className="font-bold text-gray-400 mb-4">Crayo</h3>
                <ul className="space-y-3 text-sm text-gray-600">
                  <li>✓ Basic AI voices</li>
                  <li>✓ Text videos</li>
                  <li>✓ Reddit stories</li>
                  <li>✗ Limited templates</li>
                  <li>✗ Basic audio tools</li>
                  <li>✗ No team features</li>
                </ul>
              </div>

              <div className="p-6 bg-gradient-to-br from-purple-50 to-blue-50 border-r">
                <h3 className="font-bold text-purple-600 mb-4">AiVidio</h3>
                <ul className="space-y-3 text-sm">
                  <li className="text-green-600">✓ Premium AI voices (40+ languages)</li>
                  <li className="text-green-600">✓ Advanced text videos</li>
                  <li className="text-green-600">✓ Smart Reddit stories</li>
                  <li className="text-green-600">✓ 500+ viral templates</li>
                  <li className="text-green-600">✓ Professional audio suite</li>
                  <li className="text-green-600">✓ Team collaboration</li>
                </ul>
              </div>

              <div className="p-6">
                <h3 className="font-bold text-gray-600 mb-4">Pricing</h3>
                <div className="space-y-3 text-sm">
                  <div className="text-gray-500">Crayo: $20/month</div>
                  <div className="text-purple-600 font-bold">AiVidio: $15/month</div>
                  <Badge className="bg-green-100 text-green-700 text-xs">25% Cheaper</Badge>
                </div>
              </div>
            </div>
          </div>
        </div>
      </section>

      {/* Pricing Section */}
      <section id="pricing" className="py-20 px-4 bg-gray-50">
        <div className="container mx-auto">
          <div className="text-center mb-16">
            <h2 className="text-4xl font-bold mb-4">Better Features, Better Price</h2>
            <p className="text-xl text-gray-600">25% cheaper than Crayo with 3x more features</p>
          </div>

          <div className="grid md:grid-cols-3 gap-8 max-w-5xl mx-auto">
            <Card className="border-2 hover:border-purple-200 transition-colors">
              <CardHeader>
                <CardTitle>Starter</CardTitle>
                <div className="text-3xl font-bold">
                  $9<span className="text-lg font-normal text-gray-600">/month</span>
                </div>
                <CardDescription>Perfect for beginners</CardDescription>
              </CardHeader>
              <CardContent>
                <ul className="space-y-3 mb-6">
                  <li className="flex items-center">
                    <CheckCircle className="w-4 h-4 text-green-500 mr-2" />
                    20 viral clips/month
                  </li>
                  <li className="flex items-center">
                    <CheckCircle className="w-4 h-4 text-green-500 mr-2" />
                    Basic AI voices
                  </li>
                  <li className="flex items-center">
                    <CheckCircle className="w-4 h-4 text-green-500 mr-2" />
                    100+ templates
                  </li>
                  <li className="flex items-center">
                    <CheckCircle className="w-4 h-4 text-green-500 mr-2" />
                    HD exports
                  </li>
                </ul>
                <Button className="w-full bg-transparent" variant="outline">
                  Get Started
                </Button>
              </CardContent>
            </Card>

            <Card className="border-2 border-purple-500 relative hover:border-purple-600 transition-colors">
              <Badge className="absolute -top-3 left-1/2 transform -translate-x-1/2 bg-purple-500">Beats Crayo</Badge>
              <CardHeader>
                <CardTitle>Pro</CardTitle>
                <div className="text-3xl font-bold">
                  $15<span className="text-lg font-normal text-gray-600">/month</span>
                </div>
                <CardDescription>
                  <span className="line-through text-gray-400">Crayo: $20/month</span>
                  <span className="text-green-600 ml-2">Save $5/month</span>
                </CardDescription>
              </CardHeader>
              <CardContent>
                <ul className="space-y-3 mb-6">
                  <li className="flex items-center">
                    <CheckCircle className="w-4 h-4 text-green-500 mr-2" />
                    Unlimited viral clips
                  </li>
                  <li className="flex items-center">
                    <CheckCircle className="w-4 h-4 text-green-500 mr-2" />
                    Premium AI voices (40+ languages)
                  </li>
                  <li className="flex items-center">
                    <CheckCircle className="w-4 h-4 text-green-500 mr-2" />
                    500+ viral templates
                  </li>
                  <li className="flex items-center">
                    <CheckCircle className="w-4 h-4 text-green-500 mr-2" />
                    4K exports
                  </li>
                  <li className="flex items-center">
                    <CheckCircle className="w-4 h-4 text-green-500 mr-2" />
                    Advanced audio tools
                  </li>
                  <li className="flex items-center">
                    <CheckCircle className="w-4 h-4 text-green-500 mr-2" />
                    Priority support
                  </li>
                </ul>
                <Button className="w-full bg-purple-600 hover:bg-purple-700">Start Free Trial</Button>
              </CardContent>
            </Card>

            <Card className="border-2 hover:border-purple-200 transition-colors">
              <CardHeader>
                <CardTitle>Agency</CardTitle>
                <div className="text-3xl font-bold">
                  $39<span className="text-lg font-normal text-gray-600">/month</span>
                </div>
                <CardDescription>For teams and agencies</CardDescription>
              </CardHeader>
              <CardContent>
                <ul className="space-y-3 mb-6">
                  <li className="flex items-center">
                    <CheckCircle className="w-4 h-4 text-green-500 mr-2" />
                    Everything in Pro
                  </li>
                  <li className="flex items-center">
                    <CheckCircle className="w-4 h-4 text-green-500 mr-2" />
                    Team collaboration
                  </li>
                  <li className="flex items-center">
                    <CheckCircle className="w-4 h-4 text-green-500 mr-2" />
                    White-label exports
                  </li>
                  <li className="flex items-center">
                    <CheckCircle className="w-4 h-4 text-green-500 mr-2" />
                    API access
                  </li>
                  <li className="flex items-center">
                    <CheckCircle className="w-4 h-4 text-green-500 mr-2" />
                    Custom templates
                  </li>
                  <li className="flex items-center">
                    <CheckCircle className="w-4 h-4 text-green-500 mr-2" />
                    24/7 support
                  </li>
                </ul>
                <Button className="w-full bg-transparent" variant="outline">
                  Contact Sales
                </Button>
              </CardContent>
            </Card>
          </div>
        </div>
      </section>

      {/* CTA Section */}
      <section className="py-20 px-4 bg-gradient-to-r from-purple-600 to-blue-600 text-white">
        <div className="container mx-auto text-center">
          <h2 className="text-4xl font-bold mb-4">Ready to Transform Your YouTube Channel?</h2>
          <p className="text-xl mb-8 opacity-90">Join thousands of creators who are scaling their channels with AI</p>
          <Button size="lg" className="bg-white text-purple-600 hover:bg-gray-100" asChild>
            <Link href="/signup">
              Start Your Free Trial Today <ArrowRight className="ml-2 w-4 h-4" />
            </Link>
          </Button>
        </div>
      </section>

      {/* Footer */}
      <footer className="bg-gray-900 text-white py-12 px-4">
        <div className="container mx-auto">
          <div className="grid md:grid-cols-4 gap-8">
            <div>
              <div className="flex items-center space-x-2 mb-4">
                <div className="w-8 h-8 bg-gradient-to-r from-purple-600 to-blue-600 rounded-lg flex items-center justify-center">
                  <Play className="w-4 h-4 text-white" />
                </div>
                <span className="text-xl font-bold">AiVidio</span>
              </div>
              <p className="text-gray-400">AI-powered YouTube automation for creators</p>
            </div>
            <div>
              <h3 className="font-semibold mb-4">Product</h3>
              <ul className="space-y-2 text-gray-400">
                <li>
                  <Link href="#features">Features</Link>
                </li>
                <li>
                  <Link href="#pricing">Pricing</Link>
                </li>
                <li>
                  <Link href="/api">API</Link>
                </li>
              </ul>
            </div>
            <div>
              <h3 className="font-semibold mb-4">Company</h3>
              <ul className="space-y-2 text-gray-400">
                <li>
                  <Link href="/about">About</Link>
                </li>
                <li>
                  <Link href="/blog">Blog</Link>
                </li>
                <li>
                  <Link href="/careers">Careers</Link>
                </li>
              </ul>
            </div>
            <div>
              <h3 className="font-semibold mb-4">Support</h3>
              <ul className="space-y-2 text-gray-400">
                <li>
                  <Link href="/help">Help Center</Link>
                </li>
                <li>
                  <Link href="/contact">Contact</Link>
                </li>
                <li>
                  <Link href="/privacy">Privacy</Link>
                </li>
              </ul>
            </div>
          </div>
          <div className="border-t border-gray-800 mt-8 pt-8 text-center text-gray-400">
            <p>&copy; 2024 AiVidio. All rights reserved.</p>
          </div>
        </div>
      </footer>
    </div>
  )
}
