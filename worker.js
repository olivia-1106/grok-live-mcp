export default {
  async fetch(request, env) {
    const response = await env.ASSETS.fetch(request);
    if (response.status === 404) {
      const index = await env.ASSETS.fetch(new Request(new URL("/", request.url), request));
      if (index.status === 200) return index;
    }
    return response;
  },
};
