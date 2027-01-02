// Translates one .mdx file away from the console's page, which can end it.
import { read } from "./mdx";

self.onmessage = ({ data }: MessageEvent<string>) =>
  self.postMessage(read(data));
