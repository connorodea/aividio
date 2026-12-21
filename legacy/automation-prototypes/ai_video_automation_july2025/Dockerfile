FROM node:18-alpine

# Install FFmpeg
RUN apk add --no-cache ffmpeg

# Set working directory
WORKDIR /app

# Copy package files
COPY package*.json ./

# Install dependencies
RUN npm ci --only=production

# Copy source code
COPY . .

# Build the application
RUN npm run build

# Create directories for video processing
RUN mkdir -p public/generated-videos public/assets temp

# Expose port
EXPOSE 3000

# Start the application
CMD ["npm", "start"]
