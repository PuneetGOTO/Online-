/* The Natural Earth atlas stores 1:110m land coverage, 1:50m shaded relief,
   and coastline emphasis in its red, green, and blue channels.
   https://www.naturalearthdata.com/about/terms-of-use/ */
(() => {
  const ATLAS_URL = '/static/livemap-atlas.png';

  const VERTEX = `#version 300 es
    in vec2 position;
    void main() { gl_Position = vec4(position, 0.0, 1.0); }
  `;

  const FRAGMENT = `#version 300 es
    precision highp float;
    uniform vec2 center;
    uniform float radius;
    uniform vec4 rotation;
    uniform sampler2D atlas;
    out vec4 color;
    const float PI = 3.14159265359;

    float gridLine(float degrees, float spacing) {
      float d = abs(fract(degrees / spacing + 0.5) - 0.5);
      vec2 gradient = abs(vec2(dFdx(degrees), dFdy(degrees)));
      vec2 wrapped = min(gradient, abs(360.0 - gradient));
      float pixel = (wrapped.x + wrapped.y) / spacing;
      return 1.0 - smoothstep(0.0, clamp(pixel, 0.002, 0.19), d);
    }

    void main() {
      vec2 q = (gl_FragCoord.xy - center) / radius;
      float distanceToCenter = length(q);
      if (distanceToCenter > 1.14) discard;
      float edge = (distanceToCenter - 1.0) * radius;
      vec2 rimDirection = q / max(distanceToCenter, 0.001);
      float rimLight = clamp(0.48 + dot(rimDirection, vec2(-0.31, 0.43)), 0.14, 1.0);

      float z = sqrt(max(0.0, 1.0 - dot(q, q)));
      vec3 n = vec3(q, z);
      vec3 lightDirection = normalize(vec3(-0.51, 0.62, 0.76));
      float light = smoothstep(-0.48, 0.94, dot(n, lightDirection));
      float meridianZ = rotation.w * z - rotation.z * q.y;
      vec3 world = vec3(
        rotation.x * q.x - rotation.y * meridianZ,
        rotation.w * q.y + rotation.z * z,
        rotation.y * q.x + rotation.x * meridianZ
      );
      float lon = atan(world.x, world.z);
      float lat = asin(clamp(world.y, -1.0, 1.0));
      vec2 uv = vec2(lon / (2.0 * PI) + 0.5, 0.5 - lat / PI);
      vec2 uvDx = dFdx(uv);
      vec2 uvDy = dFdy(uv);
      // Preserve the texture footprint where longitude wraps across the date line.
      uvDx.x -= round(uvDx.x);
      uvDy.x -= round(uvDy.x);
      vec3 maps = textureGrad(atlas, uv, uvDx, uvDy).rgb;

      vec3 ocean = mix(vec3(0.019, 0.049, 0.105), vec3(0.078, 0.236, 0.340), light);
      vec3 land = mix(vec3(0.093, 0.214, 0.278), vec3(0.225, 0.541, 0.572), light);
      land *= 0.73 + 0.44 * maps.g / max(maps.r, 0.01);
      land += maps.b * vec3(0.120, 0.205, 0.172) * (0.35 + light * 0.65);

      float graticule = max(gridLine(degrees(lat), 15.0),
        gridLine(degrees(lon), 15.0) * smoothstep(0.08, 0.48, cos(lat)));
      float equator = gridLine(degrees(lat), 180.0);
      vec3 surface = mix(ocean, land, maps.r);
      surface += (graticule * 0.055 + equator * 0.036) * vec3(0.58, 0.91, 1.0)
        * smoothstep(0.05, 0.45, z) * (0.45 + 0.55 * light);

      float atmosphere = pow(1.0 - z, 4.0) * rimLight;
      surface += vec3(0.102, 0.322, 0.510) * atmosphere;
      surface += vec3(0.20, 0.39, 0.48) * exp(-abs(edge) * 0.78) * rimLight;
      float coverage = 1.0 - smoothstep(-0.65, 0.75, edge);
      float halo = (0.38 * exp(-max(0.0, edge) / max(2.0, radius * 0.023))
        + 0.20 * exp(-max(0.0, edge) / max(3.0, radius * 0.051))) * rimLight;
      float opacity = coverage + (1.0 - coverage) * halo;
      // 最外圈再淡出一次，避免在 discard 邊界留下硬邊
      opacity *= 1.0 - smoothstep(1.09, 1.14, distanceToCenter);
      vec3 sky = vec3(0.22, 0.56, 0.91);
      vec3 rgb = mix(sky, clamp(surface, 0.0, 1.0), coverage);
      // 畫布宣告 premultipliedAlpha，輸出必須是預乘色，
      // 否則低 alpha 的光暈會被當成不透明亮色，變成一圈實心藍環。
      color = vec4(rgb * opacity, opacity);
    }
  `;

  function compile(gl, type, source) {
    const shader = gl.createShader(type);
    gl.shaderSource(shader, source);
    gl.compileShader(shader);
    if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
      const error = gl.getShaderInfoLog(shader);
      gl.deleteShader(shader);
      throw new Error(error);
    }
    return shader;
  }

  class GlobeSurface {
    constructor(canvas) {
      this.canvas = canvas;
      this.gl = canvas.getContext('webgl2', { antialias: false, premultipliedAlpha: true });
      this.renderer = null;
      this.image = new Image();
      this.image.onload = () => {
        this.lastFrame = null;
        if (this.renderer) this.uploadTexture();
      };
      this.image.src = ATLAS_URL;

      canvas.addEventListener('webglcontextlost', (event) => {
        event.preventDefault();
        this.renderer = null;
        this.lastFrame = null;
        canvas.style.visibility = 'hidden';
      });
      canvas.addEventListener('webglcontextrestored', () => {
        this.initialize();
        this.lastFrame = null;
      });
      this.initialize();
    }

    initialize() {
      const gl = this.gl;
      if (!gl) return;
      try {
        const vertex = compile(gl, gl.VERTEX_SHADER, VERTEX);
        const fragment = compile(gl, gl.FRAGMENT_SHADER, FRAGMENT);
        const program = gl.createProgram();
        gl.attachShader(program, vertex);
        gl.attachShader(program, fragment);
        gl.linkProgram(program);
        gl.deleteShader(vertex);
        gl.deleteShader(fragment);
        if (!gl.getProgramParameter(program, gl.LINK_STATUS)) {
          throw new Error(gl.getProgramInfoLog(program));
        }
        gl.useProgram(program);
        const vertices = gl.createBuffer();
        gl.bindBuffer(gl.ARRAY_BUFFER, vertices);
        gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW);
        const position = gl.getAttribLocation(program, 'position');
        gl.enableVertexAttribArray(position);
        gl.vertexAttribPointer(position, 2, gl.FLOAT, false, 0, 0);

        const texture = gl.createTexture();
        gl.bindTexture(gl.TEXTURE_2D, texture);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.REPEAT);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGB, 1, 1, 0, gl.RGB, gl.UNSIGNED_BYTE, new Uint8Array([0, 0, 0]));
        this.renderer = {
          center: gl.getUniformLocation(program, 'center'),
          radius: gl.getUniformLocation(program, 'radius'),
          rotation: gl.getUniformLocation(program, 'rotation'),
        };
        this.canvas.style.visibility = '';
        if (this.image.naturalWidth) this.uploadTexture();
      } catch (err) {
        console.warn('[livemap globe surface]', err);
      }
    }

    uploadTexture() {
      const gl = this.gl;
      gl.pixelStorei(gl.UNPACK_COLORSPACE_CONVERSION_WEBGL, gl.NONE);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGB, gl.RGB, gl.UNSIGNED_BYTE, this.image);
      gl.generateMipmap(gl.TEXTURE_2D);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
    }

    draw(ctx, w, h, dpr, cx, cy, radius, rotation, now) {
      if (!this.renderer) {
        this.drawFallback(ctx, cx, cy, radius, rotation, now);
        return;
      }
      const canvas = this.canvas;
      const pixelW = Math.round(w * dpr);
      const pixelH = Math.round(h * dpr);
      const frame = [pixelW, pixelH, cx, cy, radius, ...rotation];
      if (this.lastFrame && frame.every((value, i) => value === this.lastFrame[i])) return;
      this.lastFrame = frame;

      const gl = this.gl;
      if (canvas.width !== pixelW || canvas.height !== pixelH) {
        canvas.width = pixelW;
        canvas.height = pixelH;
      }
      gl.viewport(0, 0, pixelW, pixelH);
      gl.clearColor(0, 0, 0, 0);
      gl.clear(gl.COLOR_BUFFER_BIT);
      gl.uniform2f(this.renderer.center, cx * dpr, pixelH - cy * dpr);
      gl.uniform1f(this.renderer.radius, radius * dpr);
      gl.uniform4f(this.renderer.rotation, ...rotation);
      gl.drawArrays(gl.TRIANGLES, 0, 3);
    }

    // Reproject a smaller atlas on Canvas when WebGL is unavailable.
    drawFallback(ctx, cx, cy, radius, rotation, now) {
      if (!this.fallback) {
        const buffer = document.createElement('canvas');
        buffer.width = 192;
        buffer.height = 192;
        const surface = buffer.getContext('2d');
        this.fallback = { buffer, surface, frame: surface.createImageData(192, 192), lastTime: -Infinity };
      }
      const { buffer, surface, frame } = this.fallback;
      const halo = ctx.createRadialGradient(cx, cy, radius * 0.98, cx, cy, radius * 1.12);
      halo.addColorStop(0, 'rgba(77, 158, 241, 0.45)');
      halo.addColorStop(1, 'rgba(77, 158, 241, 0)');
      ctx.fillStyle = halo;
      ctx.fillRect(cx - radius * 1.12, cy - radius * 1.12, radius * 2.24, radius * 2.24);

      if (!this.fallback.atlas && this.image.naturalWidth) {
        const atlas = document.createElement('canvas');
        atlas.width = 1024;
        atlas.height = 512;
        const pixels = atlas.getContext('2d');
        pixels.drawImage(this.image, 0, 0, atlas.width, atlas.height);
        this.fallback.atlas = pixels.getImageData(0, 0, atlas.width, atlas.height);
        this.fallback.lastTime = -Infinity;
      }

      if (now - this.fallback.lastTime >= 1 / 28 &&
          !rotation.every((value, i) => value === this.fallback.rotation?.[i])) {
        this.fallback.lastTime = now;
        this.fallback.rotation = this.fallback.atlas ? rotation : null;
        const atlas = this.fallback.atlas;
        const [cyaw, syaw, spitch, cpitch] = rotation;
        const half = buffer.width / 2;
        for (let y = 0; y < buffer.height; y += 1) {
          const qy = (half - y - 0.5) / half;
          for (let x = 0; x < buffer.width; x += 1) {
            const qx = (x + 0.5 - half) / half;
            const length = Math.hypot(qx, qy);
            if (length > 1) continue;
            const z = Math.sqrt(1 - length * length);
            const light = Math.max(0, Math.min(1, 0.32 - 0.43 * qx + 0.53 * qy + 0.62 * z));
            let land = 0;
            let relief = 0;
            let coast = 0;
            if (atlas) {
              const meridianZ = cpitch * z - spitch * qy;
              const lon = Math.atan2(cyaw * qx - syaw * meridianZ, syaw * qx + cyaw * meridianZ);
              const lat = Math.asin(Math.max(-1, Math.min(1, cpitch * qy + spitch * z)));
              const u = Math.floor((lon / (2 * Math.PI) + 0.5) * atlas.width) % atlas.width;
              const v = Math.min(atlas.height - 1, Math.floor((0.5 - lat / Math.PI) * atlas.height));
              const i = (v * atlas.width + u) * 4;
              land = atlas.data[i] / 255;
              relief = atlas.data[i + 1] / 255;
              coast = atlas.data[i + 2] / 255;
            }
            const rim = (1 - z) ** 4;
            const i = (y * buffer.width + x) * 4;
            frame.data[i] = 7 + 15 * light + 28 * land * light + 11 * relief + 20 * coast + 32 * rim;
            frame.data[i + 1] = 15 + 44 * light + 52 * land * light + 28 * relief + 30 * coast + 66 * rim;
            frame.data[i + 2] = 34 + 49 * light + 42 * land * light + 29 * relief + 28 * coast + 104 * rim;
            frame.data[i + 3] = Math.min(255, (1 - length) * half * 255);
          }
        }
        surface.putImageData(frame, 0, 0);
      }
      ctx.drawImage(buffer, cx - radius, cy - radius, radius * 2, radius * 2);
    }
  }

  window.LiveMapEarth = GlobeSurface;
})();
