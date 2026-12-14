(() => {
  const VERTEX_SHADER = `#version 300 es
    in vec2 a_position;
    out vec2 v_uv;
    void main() {
      v_uv = vec2(a_position.x * 0.5 + 0.5, 0.5 - a_position.y * 0.5);
      gl_Position = vec4(a_position, 0.0, 1.0);
    }
  `;

  const STATS_WIDTH = 64;
  const STATS_HEIGHT = 64;

  const STATS_SHADER = `#version 300 es
    precision highp float;
    in vec2 v_uv;
    out vec4 fragColor;
    uniform sampler2D u_texture;
    void main() {
      fragColor = texture(u_texture, v_uv);
    }
  `;

  const COLOR_SHADER = `#version 300 es
    precision highp float;
    in vec2 v_uv;
    out vec4 fragColor;
    uniform sampler2D u_texture;
    uniform float u_gain;
    uniform vec3 u_whiteBalance;
    uniform float u_redGain;
    uniform float u_gamma;
    uniform float u_saturation;
    uniform float u_detailBoost;
    uniform vec2 u_texel;
    float luma(vec3 c) {
      return dot(c, vec3(0.299, 0.587, 0.114));
    }
    float sampleLuma(vec2 uv) {
      return luma(texture(u_texture, clamp(uv, vec2(0.0), vec2(1.0))).rgb) * u_gain;
    }
    void main() {
      vec3 color = texture(u_texture, v_uv).rgb;
      color = clamp(color * u_gain * u_whiteBalance, 0.0, 1.0);
      color.r = clamp(color.r * u_redGain, 0.0, 1.0);
      float dx = u_texel.x;
      float dy = u_texel.y;
      float avg8 = (
        sampleLuma(v_uv + vec2(-dx, -dy)) +
        sampleLuma(v_uv + vec2(0.0, -dy)) +
        sampleLuma(v_uv + vec2(dx, -dy)) +
        sampleLuma(v_uv + vec2(-dx, 0.0)) +
        sampleLuma(v_uv + vec2(dx, 0.0)) +
        sampleLuma(v_uv + vec2(-dx, dy)) +
        sampleLuma(v_uv + vec2(0.0, dy)) +
        sampleLuma(v_uv + vec2(dx, dy))
      ) * 0.125;
      float currentLuma = luma(color);
      float detailLuma = clamp(currentLuma + u_detailBoost * (currentLuma - avg8), 0.0, 1.0);
      color = clamp(color + vec3(detailLuma - currentLuma), 0.0, 1.0);
      color = pow(max(color, vec3(0.0001)), vec3(u_gamma));
      float gray = luma(color);
      color = clamp(mix(vec3(gray), color, u_saturation), 0.0, 1.0);
      fragColor = vec4(color, 1.0);
    }
  `;

  const DEFAULTS = {
    targetBrightness: 127,
    minGain: 0.5,
    maxGain: 2.2,
    gainResponse: 0.16,
    minGamma: 0.59,
    maxGamma: 1.21,
    gammaResponse: 0.14,
    grayWorldBlend: 0.55,
    colorResponse: 0.12,
    redBlueStrength: 0.25,
    detailBoost: 0.06,
    saturation: 1.1,
  };

  class GpuColorCorrection {
    constructor(canvas) {
      this.canvas = canvas;
      this.gl = canvas.getContext("webgl2", {
        alpha: false,
        antialias: false,
        powerPreference: "high-performance",
      });
      if (!this.gl) throw new Error("WebGL2 is not available");

      const gl = this.gl;
      this.colorProgram = this.createProgram(COLOR_SHADER);
      this.statsProgram = this.createProgram(STATS_SHADER);
      this.texture = gl.createTexture();
      this.statsTexture = gl.createTexture();
      this.framebuffer = gl.createFramebuffer();
      this.vertexBuffer = gl.createBuffer();
      this.statsReadBuffer = gl.createBuffer();
      if (!this.texture || !this.statsTexture || !this.framebuffer || !this.vertexBuffer || !this.statsReadBuffer) {
        throw new Error("Could not allocate WebGL resources");
      }

      gl.bindBuffer(gl.ARRAY_BUFFER, this.vertexBuffer);
      gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([
        -1, -1, 1, -1, -1, 1,
        -1, 1, 1, -1, 1, 1,
      ]), gl.STATIC_DRAW);
      gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, false);

      this.setupTexture(this.texture);
      this.setupTexture(this.statsTexture);
      gl.bindTexture(gl.TEXTURE_2D, this.statsTexture);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA8, STATS_WIDTH, STATS_HEIGHT, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
      gl.bindFramebuffer(gl.FRAMEBUFFER, this.framebuffer);
      gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, this.statsTexture, 0);
      if (gl.checkFramebufferStatus(gl.FRAMEBUFFER) !== gl.FRAMEBUFFER_COMPLETE) {
        throw new Error("Could not create the GPU color-sampling buffer");
      }
      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      gl.bindBuffer(gl.PIXEL_PACK_BUFFER, this.statsReadBuffer);
      gl.bufferData(gl.PIXEL_PACK_BUFFER, STATS_WIDTH * STATS_HEIGHT * 4, gl.STREAM_READ);
      gl.bindBuffer(gl.PIXEL_PACK_BUFFER, null);

      this.colorLocations = this.locations(this.colorProgram, [
        "u_texture", "u_gain", "u_whiteBalance", "u_redGain", "u_gamma", "u_saturation",
        "u_detailBoost", "u_texel",
      ]);
      this.statsLocations = this.locations(this.statsProgram, ["u_texture"]);
      this.pixels = new Uint8Array(STATS_WIDTH * STATS_HEIGHT * 4);
      this.colorHistograms = new Uint32Array(256 * 3);
      this.textureWidth = 0;
      this.textureHeight = 0;
      this.gain = 1;
      this.gamma = 0.85;
      this.whiteBalance = [1, 1, 1];
      this.redGain = 1;
      this.nextStatsAt = 0;
      this.statsFence = null;
      this.disposed = false;
    }

    createProgram(fragmentSource) {
      const gl = this.gl;
      const compile = (type, source) => {
        const shader = gl.createShader(type);
        if (!shader) throw new Error("Could not allocate a WebGL shader");
        gl.shaderSource(shader, source);
        gl.compileShader(shader);
        if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
          const message = gl.getShaderInfoLog(shader) || "Unknown shader compilation error";
          gl.deleteShader(shader);
          throw new Error(message);
        }
        return shader;
      };

      const vertex = compile(gl.VERTEX_SHADER, VERTEX_SHADER);
      const fragment = compile(gl.FRAGMENT_SHADER, fragmentSource);
      const program = gl.createProgram();
      if (!program) throw new Error("Could not allocate a WebGL program");
      gl.attachShader(program, vertex);
      gl.attachShader(program, fragment);
      gl.bindAttribLocation(program, 0, "a_position");
      gl.linkProgram(program);
      gl.deleteShader(vertex);
      gl.deleteShader(fragment);
      if (!gl.getProgramParameter(program, gl.LINK_STATUS)) {
        const message = gl.getProgramInfoLog(program) || "Unknown shader link error";
        gl.deleteProgram(program);
        throw new Error(message);
      }
      return program;
    }

    locations(program, names) {
      const gl = this.gl;
      const result = {};
      names.forEach((name) => { result[name] = gl.getUniformLocation(program, name); });
      return result;
    }

    setupTexture(texture) {
      const gl = this.gl;
      gl.bindTexture(gl.TEXTURE_2D, texture);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    }

    updateAutoSettings(now) {
      const gl = this.gl;
      if (this.statsFence) {
        const status = gl.clientWaitSync(this.statsFence, 0, 0);
        if (status === gl.WAIT_FAILED) throw new Error("GPU color-sampling readback failed");
        if (status === gl.ALREADY_SIGNALED || status === gl.CONDITION_SATISFIED) {
          gl.bindBuffer(gl.PIXEL_PACK_BUFFER, this.statsReadBuffer);
          gl.getBufferSubData(gl.PIXEL_PACK_BUFFER, 0, this.pixels);
          gl.bindBuffer(gl.PIXEL_PACK_BUFFER, null);
          gl.deleteSync(this.statsFence);
          this.statsFence = null;
          this.applyAutoSettings();
        }
      }
      if (now < this.nextStatsAt || this.statsFence) return;
      this.nextStatsAt = now + 250;
      gl.bindFramebuffer(gl.FRAMEBUFFER, this.framebuffer);
      gl.viewport(0, 0, STATS_WIDTH, STATS_HEIGHT);
      gl.useProgram(this.statsProgram);
      gl.activeTexture(gl.TEXTURE0);
      gl.bindTexture(gl.TEXTURE_2D, this.texture);
      gl.uniform1i(this.statsLocations.u_texture, 0);
      gl.bindBuffer(gl.ARRAY_BUFFER, this.vertexBuffer);
      gl.enableVertexAttribArray(0);
      gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
      gl.drawArrays(gl.TRIANGLES, 0, 6);
      gl.bindBuffer(gl.PIXEL_PACK_BUFFER, this.statsReadBuffer);
      gl.readPixels(0, 0, STATS_WIDTH, STATS_HEIGHT, gl.RGBA, gl.UNSIGNED_BYTE, 0);
      this.statsFence = gl.fenceSync(gl.SYNC_GPU_COMMANDS_COMPLETE, 0);
      gl.bindBuffer(gl.PIXEL_PACK_BUFFER, null);
      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      if (!this.statsFence) throw new Error("Could not synchronize GPU color sampling");
      gl.flush();
    }

    applyAutoSettings() {
      let sumGray = 0;
      let clipped = 0;
      let count = 0;
      this.colorHistograms.fill(0);
      for (let i = 0; i < this.pixels.length; i += 4) {
        const r = this.pixels[i];
        const g = this.pixels[i + 1];
        const b = this.pixels[i + 2];
        this.colorHistograms[r]++;
        this.colorHistograms[256 + g]++;
        this.colorHistograms[512 + b]++;
        sumGray += 0.299 * r + 0.587 * g + 0.114 * b;
        if (r > 245 || g > 245 || b > 245) clipped++;
        count++;
      }

      const rMean = this.trimmedChannelMean(0, count);
      const gMean = this.trimmedChannelMean(256, count);
      const bMean = this.trimmedChannelMean(512, count);
      const brightness = sumGray / count;
      const clipRatio = clipped / count;
      let desiredGain = DEFAULTS.targetBrightness / (brightness + 1e-6);
      if (clipRatio > 0.04) {
        desiredGain *= Math.max(0.65, 1 - (clipRatio - 0.04) * 2);
      }
      desiredGain = Math.max(DEFAULTS.minGain, Math.min(DEFAULTS.maxGain, desiredGain));
      this.gain += (desiredGain - this.gain) * DEFAULTS.gainResponse;

      const normalizedBrightness = Math.max(0, Math.min(1, brightness / 180));
      const desiredGamma = DEFAULTS.minGamma + normalizedBrightness * (DEFAULTS.maxGamma - DEFAULTS.minGamma);
      this.gamma += (desiredGamma - this.gamma) * DEFAULTS.gammaResponse;

      const blueToRed = bMean / (rMean + 1e-6);
      const waterCast = Math.max(0, Math.min(1, (blueToRed - 0.95) / 0.85));
      const lowLight = Math.max(0.35, Math.min(1, brightness / 90));
      const blend = Math.min(1, DEFAULTS.grayWorldBlend * (0.5 + 0.5 * waterCast));
      const mean = (rMean + gMean + bMean) / 3;
      const rawWhiteBalance = [
        Math.max(0.65, Math.min(1.8, mean / (rMean + 1e-6))),
        Math.max(0.65, Math.min(1.8, mean / (gMean + 1e-6))),
        Math.max(0.65, Math.min(1.8, mean / (bMean + 1e-6))),
      ];
      const desiredWhiteBalance = rawWhiteBalance.map((gain) => 1 + blend * (gain - 1));
      const redBlueStrength = DEFAULTS.redBlueStrength * (0.4 + 0.6 * waterCast) * lowLight;
      const desiredRedGain = Math.max(1, Math.min(1.45,
        1 + redBlueStrength * Math.max(0, blueToRed - 1)));
      const colorResponse = DEFAULTS.colorResponse * (0.5 + 0.5 * waterCast) * lowLight;
      this.whiteBalance = this.whiteBalance.map((gain, index) =>
        gain + (desiredWhiteBalance[index] - gain) * colorResponse);
      this.redGain += (desiredRedGain - this.redGain) * colorResponse;
    }

    trimmedChannelMean(offset, count) {
      const trim = count * 0.08;
      const retainedEnd = count - trim;
      let cumulative = 0;
      let weightedSum = 0;
      let retainedCount = 0;
      for (let value = 0; value < 256; value++) {
        const next = cumulative + this.colorHistograms[offset + value];
        const included = Math.max(0, Math.min(next, retainedEnd) - Math.max(cumulative, trim));
        weightedSum += value * included;
        retainedCount += included;
        cumulative = next;
      }
      return weightedSum / retainedCount;
    }

    render(image, now, displayWidth, displayHeight) {
      if (this.disposed || !image.complete || !image.naturalWidth || !image.naturalHeight) return false;
      const gl = this.gl;
      if (gl.isContextLost()) throw new Error("WebGL context was lost");
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const maxWidth = Math.max(1, Math.round(displayWidth * dpr));
      const maxHeight = Math.max(1, Math.round(displayHeight * dpr));
      const scale = Math.min(1, maxWidth / image.naturalWidth, maxHeight / image.naturalHeight, 1920 / image.naturalWidth, 1080 / image.naturalHeight);
      const outputWidth = Math.max(1, Math.round(image.naturalWidth * scale));
      const outputHeight = Math.max(1, Math.round(image.naturalHeight * scale));
      if (this.canvas.width !== outputWidth || this.canvas.height !== outputHeight) {
        this.canvas.width = outputWidth;
        this.canvas.height = outputHeight;
      }

      gl.activeTexture(gl.TEXTURE0);
      gl.bindTexture(gl.TEXTURE_2D, this.texture);
      if (this.textureWidth !== image.naturalWidth || this.textureHeight !== image.naturalHeight) {
        this.textureWidth = image.naturalWidth;
        this.textureHeight = image.naturalHeight;
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA8, this.textureWidth, this.textureHeight, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
      }
      gl.texSubImage2D(gl.TEXTURE_2D, 0, 0, 0, gl.RGBA, gl.UNSIGNED_BYTE, image);
      this.updateAutoSettings(now);

      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      gl.viewport(0, 0, this.canvas.width, this.canvas.height);
      gl.useProgram(this.colorProgram);
      gl.bindBuffer(gl.ARRAY_BUFFER, this.vertexBuffer);
      gl.enableVertexAttribArray(0);
      gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
      gl.uniform1i(this.colorLocations.u_texture, 0);
      gl.uniform1f(this.colorLocations.u_gain, this.gain);
      gl.uniform3fv(this.colorLocations.u_whiteBalance, this.whiteBalance);
      gl.uniform1f(this.colorLocations.u_redGain, this.redGain);
      gl.uniform1f(this.colorLocations.u_gamma, this.gamma);
      gl.uniform1f(this.colorLocations.u_saturation, DEFAULTS.saturation);
      gl.uniform1f(this.colorLocations.u_detailBoost, DEFAULTS.detailBoost);
      gl.uniform2f(this.colorLocations.u_texel, 1 / image.naturalWidth, 1 / image.naturalHeight);
      gl.drawArrays(gl.TRIANGLES, 0, 6);
      return true;
    }

    dispose() {
      if (this.disposed) return;
      this.disposed = true;
      const gl = this.gl;
      gl.deleteTexture(this.texture);
      gl.deleteTexture(this.statsTexture);
      gl.deleteFramebuffer(this.framebuffer);
      gl.deleteBuffer(this.vertexBuffer);
      gl.deleteBuffer(this.statsReadBuffer);
      if (this.statsFence) gl.deleteSync(this.statsFence);
      gl.deleteProgram(this.colorProgram);
      gl.deleteProgram(this.statsProgram);
    }
  }

  window.RovGpuColorCorrection = GpuColorCorrection;
})();
