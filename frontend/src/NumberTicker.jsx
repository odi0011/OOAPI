// Ported from Spectrum UI Number Ticker (Apache-2.0) / beUI (MIT).
// Tailwind + Motion are replaced with CSS transitions + Web Animations API.
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { formatNumber } from './formatters.mjs';

const DIGIT_HEIGHT_EM = 1.1;
const DIGITS = Array.from({ length: 10 }, (_, n) => n);
const EASE_OUT = 'cubic-bezier(0.16, 1, 0.3, 1)';

function useReducedMotion() {
  const [reduced, setReduced] = useState(() => (
    typeof window !== 'undefined' && Boolean(window.matchMedia?.('(prefers-reduced-motion: reduce)').matches)
  ));
  useEffect(() => {
    const query = window.matchMedia?.('(prefers-reduced-motion: reduce)');
    if (!query) return undefined;
    const update = () => setReduced(query.matches);
    update();
    query.addEventListener?.('change', update);
    return () => query.removeEventListener?.('change', update);
  }, []);
  return reduced;
}

export function NumberTicker({
  value,
  pad,
  duration = 0.9,
  stagger = 0.04,
  startOnView = true,
  prefix,
  suffix,
  blur = false,
  className = '',
  digitClassName = '',
  locale,
  format,
  decimals = 0,
}) {
  const containerRef = useRef(null);
  const [armed, setArmed] = useState(!startOnView);
  const [entered, setEntered] = useState(false);

  useEffect(() => {
    if (!startOnView || armed) return undefined;
    const node = containerRef.current;
    let first = 0;
    let second = 0;
    const arm = () => {
      first = requestAnimationFrame(() => { second = requestAnimationFrame(() => setArmed(true)); });
    };
    if (!node || typeof IntersectionObserver === 'undefined') {
      arm();
      return () => { cancelAnimationFrame(first); cancelAnimationFrame(second); };
    }
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) {
        observer.disconnect();
        arm();
      }
    }, { threshold: 0.6 });
    observer.observe(node);
    return () => {
      observer.disconnect();
      cancelAnimationFrame(first);
      cancelAnimationFrame(second);
    };
  }, [startOnView, armed]);

  const text = useMemo(() => {
    const rounded = Math.round(value);
    const formatted = format
      ? format(value)
      : locale
        ? formatNumber(value, {
          locale: typeof locale === 'string' ? locale : undefined,
          minimumFractionDigits: decimals,
          maximumFractionDigits: decimals,
          fallback: '0',
        })
        : decimals
          ? value.toFixed(decimals)
          : rounded.toString();
    return pad ? formatted.padStart(pad, '0') : formatted;
  }, [value, pad, format, locale, decimals]);

  const glyphs = useMemo(() => {
    const chars = text.split('');
    return chars.map((char, index) => ({ char, id: `g-${chars.length - 1 - index}` }));
  }, [text]);

  const readableText = `${prefix ?? ''}${text}${suffix ?? ''}`;

  useEffect(() => {
    if (!armed || entered) return undefined;
    const total = (duration + glyphs.length * stagger) * 1000;
    const timer = window.setTimeout(() => setEntered(true), total);
    return () => window.clearTimeout(timer);
  }, [armed, entered, duration, stagger, glyphs.length]);

  return (
    <span ref={containerRef} className={`number-ticker${className ? ` ${className}` : ''}`}>
      <span className="sr-only">{readableText}</span>
      <span aria-hidden="true" className="number-ticker-view">
        {prefix ? <span>{prefix}</span> : null}
        {glyphs.map(({ char, id }, index) => {
          if (!/\d/.test(char)) {
            return <span key={id} className="number-ticker-punct">{char}</span>;
          }
          return (
            <Digit
              key={id}
              digit={armed ? Number(char) : 0}
              delay={entered ? 0 : index * stagger}
              duration={duration}
              blur={blur}
              className={digitClassName}
            />
          );
        })}
        {suffix ? <span>{suffix}</span> : null}
      </span>
    </span>
  );
}

function Digit({ digit, delay, duration, blur, className = '' }) {
  const reduce = useReducedMotion();
  const columnRef = useRef(null);
  const delayRef = useRef(delay);
  delayRef.current = delay;

  useEffect(() => {
    const node = columnRef.current;
    if (reduce || !blur || !node || !Number.isFinite(digit) || typeof node.animate !== 'function') return undefined;
    const controls = node.animate(
      [{ filter: 'blur(10px)' }, { filter: 'blur(0px)' }],
      {
        duration: Math.min(duration * 0.75, 0.32) * 1000,
        delay: delayRef.current * 1000,
        easing: EASE_OUT,
        fill: 'both',
      },
    );
    return () => {
      controls.cancel();
      node.style.filter = 'blur(0px)';
    };
  }, [blur, digit, duration, reduce]);

  const transition = reduce ? 'none' : `transform ${duration}s ${EASE_OUT} ${delay}s`;

  return (
    <span className={`number-ticker-digit${className ? ` ${className}` : ''}`}
      style={{ height: `${DIGIT_HEIGHT_EM}em` }}>
      <span ref={columnRef} className="number-ticker-column"
        style={{ transform: `translateY(-${digit * DIGIT_HEIGHT_EM}em)`, transition }}>
        {DIGITS.map((n) => (
          <span key={n} className="number-ticker-glyph">{n}</span>
        ))}
      </span>
    </span>
  );
}

export default NumberTicker;
