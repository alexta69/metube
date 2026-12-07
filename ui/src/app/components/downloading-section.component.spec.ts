import { TestBed } from '@angular/core/testing';
import { CdkDragDrop } from '@angular/cdk/drag-drop';
import { Observable, Subject, of } from 'rxjs';
import { CookieService } from 'ngx-cookie-service';
import { DownloadingSectionComponent } from './downloading-section.component';
import { DownloadsService } from '../services/downloads.service';
import { ToastService } from '../services/toast.service';
import { Download } from '../interfaces';

class DownloadsServiceStub {
  queue = new Map<string, Download>();
  queueChanged = new Subject<void>();
  updated = new Subject<void>();
  formatsChanged = new Subject<void>();
  formats = null;
  moveCalls: [string, number][] = [];
  moveResult: Observable<unknown> = of({ status: 'ok' });

  move(id: string, index: number) {
    this.moveCalls.push([id, index]);
    return this.moveResult;
  }

  // The real service's rule: listed rows take the new order in their own places.
  setQueueOrder(ids: string[]) {
    const listed = new Set(ids);
    const next = ids[Symbol.iterator]();
    const keys = Array.from(this.queue.keys(), (k) => (listed.has(k) ? (next.next().value as string) : k));
    const entries = keys.map((id) => [id, this.queue.get(id)!] as const);
    this.queue.clear();
    entries.forEach(([id, dl]) => this.queue.set(id, dl));
  }
}

const dl = (url: string, status: string) => ({ url, title: `Video ${url}`, status }) as Download;

describe('DownloadingSectionComponent', () => {
  let downloads: DownloadsServiceStub;

  beforeEach(async () => {
    localStorage.clear();
    downloads = new DownloadsServiceStub();
    // a runs, b and c wait for a slot, p waits for the user to press Start.
    for (const [url, status] of [['a', 'downloading'], ['b', 'queued'], ['c', 'queued'], ['p', 'pending']]) {
      downloads.queue.set(url, dl(url, status));
    }
    await TestBed.configureTestingModule({
      imports: [DownloadingSectionComponent],
      providers: [
        { provide: DownloadsService, useValue: downloads },
        {
          provide: CookieService,
          useValue: { get: () => '', set: () => undefined, check: () => false, delete: () => undefined },
        },
      ],
    }).compileComponents();
  });

  function create() {
    const fixture = TestBed.createComponent(DownloadingSectionComponent);
    fixture.detectChanges();
    return fixture;
  }

  const order = () => Array.from(downloads.queue.keys());
  const key = (k: string) => new KeyboardEvent('keydown', { key: k, cancelable: true });

  it('offers a drag handle only on downloads waiting for a slot', () => {
    const handles = create().nativeElement.querySelectorAll('[data-drag-handle]');
    expect(Array.from(handles).map((h) => (h as HTMLElement).dataset['dragHandle'])).toEqual(['b', 'c']);
  });

  it('only lets a drop land among the waiting downloads', () => {
    const section = create().componentInstance;
    expect([0, 1, 2, 3].map((i) => section.canDropAt(i))).toEqual([false, true, true, false]);
  });

  it('a drop shows the new order and sends the place among waiting downloads', () => {
    const fixture = create();
    const section = fixture.componentInstance;
    section.drop({ previousIndex: 2, currentIndex: 1 } as CdkDragDrop<unknown>);
    expect(order()).toEqual(['a', 'c', 'b', 'p']);
    // The rows on screen follow, not only the data behind them.
    fixture.componentRef.changeDetectorRef.markForCheck();
    fixture.detectChanges();
    const shown = fixture.nativeElement.querySelectorAll('[data-drag-handle]');
    expect(Array.from(shown).map((h) => (h as HTMLElement).dataset['dragHandle'])).toEqual(['c', 'b']);
    expect(downloads.moveCalls).toEqual([['c', 0]]);
    expect(section.moveAnnouncement).toBe('Video c moved to place 1 of 2.');
  });

  it('arrow keys, Home and End move a waiting download and leave other rows alone', () => {
    const section = create().componentInstance;
    section.onHandleKey(key('ArrowDown'), 'b');
    expect(order()).toEqual(['a', 'c', 'b', 'p']);
    section.onHandleKey(key('Home'), 'b');
    expect(order()).toEqual(['a', 'b', 'c', 'p']);
    // Already first: nothing is sent.
    section.onHandleKey(key('ArrowUp'), 'b');
    section.onHandleKey(key('Tab'), 'b');
    expect(downloads.moveCalls).toEqual([['b', 1], ['b', 0]]);
    // Enter does not move anything; it reads out how to.
    const enter = key('Enter');
    section.onHandleKey(enter, 'b');
    expect(enter.defaultPrevented).toBe(true);
    expect(section.moveAnnouncement).toContain('arrow keys');
    expect(downloads.moveCalls.length).toBe(2);
  });

  it('a click on the handle reads the hint and moves nothing', () => {
    const fixture = create();
    fixture.nativeElement.querySelector('[data-drag-handle]').click();
    expect(fixture.componentInstance.moveAnnouncement).toContain('arrow keys');
    expect(downloads.moveCalls).toEqual([]);
  });

  it('puts the old order back and says so when a move fails', () => {
    const errorSpy = vi.spyOn(TestBed.inject(ToastService), 'error').mockImplementation(() => undefined);
    downloads.moveResult = of({ status: 'error', msg: 'Only a download waiting in the queue can be moved.' });
    const section = create().componentInstance;
    section.onHandleKey(key('End'), 'b');
    expect(order()).toEqual(['a', 'b', 'c', 'p']);
    expect(section.moveAnnouncement).toBe('Could not move Video b.');
    expect(errorSpy).toHaveBeenCalledWith('Only a download waiting in the queue can be moved.');
  });

  it('a drop leaves a pending row between waiting ones where it is, as the server does', () => {
    downloads.queue.clear();
    for (const [url, status] of [['a', 'downloading'], ['b', 'queued'], ['p', 'pending'], ['c', 'queued']]) {
      downloads.queue.set(url, dl(url, status));
    }
    const section = create().componentInstance;
    // c dragged up onto b's row.
    section.drop({ previousIndex: 3, currentIndex: 1 } as CdkDragDrop<unknown>);
    expect(order()).toEqual(['a', 'c', 'p', 'b']);
    expect(downloads.moveCalls).toEqual([['c', 0]]);
    // b dragged down onto c's row.
    section.drop({ previousIndex: 3, currentIndex: 1 } as CdkDragDrop<unknown>);
    section.drop({ previousIndex: 1, currentIndex: 3 } as CdkDragDrop<unknown>);
    expect(downloads.moveCalls.at(-1)).toEqual(['b', 1]);
  });
});
