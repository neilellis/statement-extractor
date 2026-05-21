/**
 * Pre-cached example for rate limit fallback
 * This example is shown when the HuggingFace API rate limit is reached
 */

import { ExtractionResult } from './types';

export const CACHED_INPUT = `Apple Inc. announced today that it has committed to becoming carbon neutral across its entire supply chain by 2030. The tech giant's CEO, Tim Cook, stated that the company will invest $4.7 billion in renewable energy projects. Environmental groups, including Greenpeace, praised the announcement but called for faster action. The commitment comes amid growing pressure from shareholders and consumers for corporations to address climate change. Apple's sustainability report also revealed that the company has reduced its emissions by 40% since 2015.`;

/** Default input prefilled in the textarea on page load, and auto-extracted
 *  on the first visit, so the demo always opens with a populated graph. */
export const DEFAULT_INPUT = `Apple Inc. announced on October 3, 2023, a groundbreaking partnership with Google aimed at advancing artificial intelligence and machine learning across its product ecosystem. The collaboration intends to integrate Google's TensorFlow platform with Apple's existing AI initiatives, creating a more seamless and powerful user experience for iPhone, iPad, and Mac users. Tim Cook, Apple's CEO, stated, "By joining forces with Google, we are committed to harnessing the potential of AI to enhance the functionality of our devices while ensuring user privacy and security remain our top priority." The partnership marks a significant shift in the tech industry, where previously, the two companies have competently pursued individual paths.

The announcement was made during Apple's annual hardware event, which drew attention from industry leaders and enthusiasts alike. Sundar Pichai, CEO of Google, emphasized the potential impact of the technology, saying, "This collaboration is about pushing the boundaries of what AI can do while providing consumers with smarter, more personalized experiences." Analysts predict that this partnership could lead to a substantial increase in the adoption of AI capabilities in mobile devices, estimating a 30% rise in the use of machine learning applications over the next two years. With the tech landscape continually evolving, the partnership underscores the necessity for major players to work together to innovate while navigating growing consumer expectations and regulatory scrutiny.`;

export const CACHED_EXAMPLE: ExtractionResult = {
  statements: [
    {
      subject: { name: 'Apple Inc.', type: 'ORG' },
      object: { name: 'carbon neutral across its entire supply chain by 2030', type: 'EVENT' },
      predicate: 'committed to',
      text: 'Apple Inc. committed to becoming carbon neutral across its entire supply chain by 2030.',
    },
    {
      subject: { name: 'Tim Cook', type: 'PERSON' },
      object: { name: '$4.7 billion in renewable energy projects', type: 'MONEY' },
      predicate: 'stated investment of',
      text: 'Tim Cook stated that Apple will invest $4.7 billion in renewable energy projects.',
    },
    {
      subject: { name: 'Greenpeace', type: 'ORG' },
      object: { name: 'the announcement', type: 'EVENT' },
      predicate: 'praised',
      text: 'Greenpeace praised the announcement but called for faster action.',
    },
    {
      subject: { name: 'shareholders and consumers', type: 'PERSON' },
      object: { name: 'corporations', type: 'ORG' },
      predicate: 'pressuring to address climate change',
      text: 'Shareholders and consumers are pressuring corporations to address climate change.',
    },
    {
      subject: { name: 'Apple', type: 'ORG' },
      object: { name: 'emissions by 40% since 2015', type: 'PERCENT' },
      predicate: 'reduced',
      text: 'Apple has reduced its emissions by 40% since 2015.',
    },
  ],
  cached: true,
  message: 'API rate limit reached. Showing cached example. Run locally for unlimited usage.',
  inputText: CACHED_INPUT,
};
