/**
 * Pre-cached example for rate limit fallback
 * This example is shown when the HuggingFace API rate limit is reached
 */

import { ExtractionResult } from './types';

export const CACHED_INPUT = `Apple Inc. announced today that it has committed to becoming carbon neutral across its entire supply chain by 2030. The tech giant's CEO, Tim Cook, stated that the company will invest $4.7 billion in renewable energy projects. Environmental groups, including Greenpeace, praised the announcement but called for faster action. The commitment comes amid growing pressure from shareholders and consumers for corporations to address climate change. Apple's sustainability report also revealed that the company has reduced its emissions by 40% since 2015.`;

/** Default input prefilled in the textarea on page load, and auto-extracted
 *  on the first visit. Matches the canonical lebron_40k_points regression
 *  fixture so the demo always shows a known-good resolution chain. */
export const LEBRON_DEFAULT_INPUT = `On October 1, 2023, LeBron James of the Los Angeles Lakers reached a significant milestone in his illustrious NBA career by surpassing 40,000 career points. This achievement makes him the first player in league history to reach this historic mark, further solidifying his reputation as one of basketball's all-time greats. James accomplished this feat in a thrilling game against the Denver Nuggets, where he scored 34 points, leading the Lakers to a 112-108 victory. In a post-game interview, James expressed gratitude to his teammates, coaches, and fans for their unwavering support throughout his journey, emphasizing that every point scored reflects years of hard work and dedication.

In light of this achievement, NBA Commissioner Adam Silver praised James for his contributions to the sport, stating, "LeBron's milestone is not only a testament to his individual talent but also to his longevity and consistency at the highest level of basketball." This historic moment occurs as the Lakers gear up for the upcoming season, aiming for a championship run after making it to the Western Conference Finals last year. With the Lakers' season opener set for October 20, fans and analysts alike are eager to see how LeBron will continue to impact the game and inspire the next generation of athletes.`;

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
