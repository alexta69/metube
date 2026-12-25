import { TestBed } from '@angular/core/testing';
import { CookieService } from 'ngx-cookie-service';
import { Subject } from 'rxjs';
import { NavbarComponent } from './navbar.component';
import { DownloadsService } from '../services/downloads.service';
import { Download } from '../interfaces';

describe('NavbarComponent', () => {
  let cookies: Map<string, string>;
  let downloads: {
    queue: Map<string, Download>;
    done: Map<string, Download>;
    queueChanged: Subject<void>;
    doneChanged: Subject<void>;
    updated: Subject<void>;
  };
  let prefersDark: boolean;
  const matchMediaBefore = Object.getOwnPropertyDescriptor(window, 'matchMedia');

  afterEach(() => {
    if (matchMediaBefore) {
      Object.defineProperty(window, 'matchMedia', matchMediaBefore);
    } else {
      delete (window as { matchMedia?: unknown }).matchMedia;
    }
  });

  beforeEach(async () => {
    cookies = new Map();
    prefersDark = false;
    downloads = {
      queue: new Map(),
      done: new Map(),
      queueChanged: new Subject<void>(),
      doneChanged: new Subject<void>(),
      updated: new Subject<void>(),
    };
    Object.defineProperty(window, 'matchMedia', {
      writable: true,
      configurable: true,
      value: () => ({ matches: prefersDark, addEventListener: vi.fn(), removeEventListener: vi.fn() }),
    });
    await TestBed.configureTestingModule({
      imports: [NavbarComponent],
      providers: [
        { provide: DownloadsService, useValue: downloads },
        {
          provide: CookieService,
          useValue: {
            check: (name: string) => cookies.has(name),
            get: (name: string) => cookies.get(name) ?? '',
            set: (name: string, value: string) => cookies.set(name, value),
          },
        },
      ],
    }).compileComponents();
  });

  function create() {
    const fixture = TestBed.createComponent(NavbarComponent);
    fixture.detectChanges();
    return fixture;
  }

  const metrics = (fixture: ReturnType<typeof create>) =>
    Array.from((fixture.nativeElement as HTMLElement).querySelectorAll('.metric')).map((m) => m.textContent?.trim());

  const entry = (status: string, speed = 0) => ({ status, speed }) as unknown as Download;

  it('counts the downloads that were loaded before it was created', () => {
    downloads.queue.set('a', entry('downloading', 2048));
    downloads.queue.set('b', entry('postprocessing'));
    downloads.queue.set('c', entry('pending'));
    downloads.done.set('d', entry('finished'));
    downloads.done.set('e', entry('error'));

    expect(metrics(create())).toEqual(['2 downloading', '1 queued', '1 completed', '1 failed', '2 KB/s']);
  });

  it('shows a count only while there is something to count, and follows each kind of change', () => {
    const fixture = create();
    expect(metrics(fixture)).toEqual([]);

    downloads.queue.set('a', entry('queued'));
    downloads.queueChanged.next();
    fixture.detectChanges();
    expect(metrics(fixture)).toEqual(['1 queued']);

    downloads.queue.set('a', entry('downloading'));
    downloads.updated.next();
    fixture.detectChanges();
    expect(metrics(fixture)).toEqual(['1 downloading']);

    downloads.queue.delete('a');
    downloads.done.set('a', entry('finished'));
    downloads.doneChanged.next();
    fixture.detectChanges();
    expect(metrics(fixture)).toEqual(['1 completed']);
  });

  it('applies the theme the cookie names, and Auto follows the system setting', () => {
    cookies.set('metube_theme', 'light');
    create();
    expect(document.documentElement.getAttribute('data-bs-theme')).toBe('light');

    cookies.set('metube_theme', 'auto');
    prefersDark = true;
    create();
    expect(document.documentElement.getAttribute('data-bs-theme')).toBe('dark');

    cookies.delete('metube_theme');
    prefersDark = false;
    const fixture = create();
    expect(fixture.componentInstance.activeTheme?.id).toBe('auto');
    expect(document.documentElement.getAttribute('data-bs-theme')).toBe('auto');
  });

  it('remembers a chosen theme in the cookie the server reads', () => {
    const navbar = create().componentInstance;

    navbar.themeChanged(navbar.themes.find((t) => t.id === 'dark')!);

    expect(cookies.get('metube_theme')).toBe('dark');
    expect(document.documentElement.getAttribute('data-bs-theme')).toBe('dark');
    expect(navbar.activeTheme?.id).toBe('dark');
  });
});
