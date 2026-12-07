import { CdkDrag, CdkDragDrop, CdkDragHandle, CdkDragPreview, CdkDropList } from '@angular/cdk/drag-drop';
import {
  ChangeDetectionStrategy,
  ChangeDetectorRef,
  Component,
  DestroyRef,
  ElementRef,
  Injector,
  OnDestroy,
  afterNextRender,
  inject,
  viewChild,
} from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FontAwesomeModule } from '@fortawesome/angular-fontawesome';
import {
  faChevronDown,
  faChevronRight,
  faClock,
  faDownload,
  faExternalLinkAlt,
  faGripVertical,
  faTrashAlt,
} from '@fortawesome/free-solid-svg-icons';
import { NgbProgressbar } from '@ng-bootstrap/ng-bootstrap';
import { merge } from 'rxjs';
import { actionError } from '../action-result';
import { catalogTypes, formatLabel } from '../catalog-labels';
import { Download } from '../interfaces';
import { EtaPipe, SpeedPipe } from '../pipes';
import { DownloadsService } from '../services/downloads.service';
import { SettingsStore } from '../services/settings-store.service';
import { ToastService } from '../services/toast.service';
import { SelectAllCheckboxComponent } from './master-checkbox.component';
import { ItemCheckboxComponent } from './slave-checkbox.component';

const REORDER_HINT =
  'Use the up and down arrow keys, Home or End to move it in the queue. ' +
  'With a screen reader, switch to focus mode first.';

/** The Downloading section: queued, pending, scheduled and running downloads. */
@Component({
  selector: 'app-downloading-section',
  changeDetection: ChangeDetectionStrategy.OnPush,
  imports: [
    CdkDrag,
    CdkDragHandle,
    CdkDragPreview,
    CdkDropList,
    FontAwesomeModule,
    NgbProgressbar,
    EtaPipe,
    SpeedPipe,
    SelectAllCheckboxComponent,
    ItemCheckboxComponent,
  ],
  templateUrl: './downloading-section.component.html',
  styleUrl: './downloading-section.component.sass',
})
export class DownloadingSectionComponent implements OnDestroy {
  readonly downloads = inject(DownloadsService);
  private toasts = inject(ToastService);
  private settings = inject(SettingsStore);
  private cdr = inject(ChangeDetectorRef);
  private destroyRef = inject(DestroyRef);
  private injector = inject(Injector);
  private host = inject<ElementRef<HTMLElement>>(ElementRef);

  collapsed = this.settings.get('metube_downloading_collapsed') === 'true';
  selectedCount = 0;
  readonly masterCheckbox = viewChild<SelectAllCheckboxComponent>('queueMasterCheckboxRef');
  private liveCountdownTimer?: ReturnType<typeof setInterval>;

  readonly faChevronDown = faChevronDown;
  readonly faChevronRight = faChevronRight;
  readonly faClock = faClock;
  readonly faDownload = faDownload;
  readonly faExternalLinkAlt = faExternalLinkAlt;
  readonly faTrashAlt = faTrashAlt;
  readonly faGripVertical = faGripVertical;
  readonly reorderHint = REORDER_HINT;
  /** Read out by screen readers after a move. */
  moveAnnouncement = '';

  constructor() {
    this.downloads.queueChanged.pipe(takeUntilDestroyed(this.destroyRef)).subscribe(() => {
      // Undefined until the view exists; the first render reads the list itself.
      this.masterCheckbox()?.selectionChanged();
    });
    merge(this.downloads.queueChanged, this.downloads.updated, this.downloads.formatsChanged)
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe(() => {
        this.syncLiveCountdownTimer();
        this.cdr.markForCheck();
      });
    this.syncLiveCountdownTimer();
  }

  ngOnDestroy() {
    if (this.liveCountdownTimer) {
      clearInterval(this.liveCountdownTimer);
    }
  }

  // Not the keyvalue pipe: its differ only sees added, removed or changed
  // entries, so a reordered queue would keep showing the old order.
  rows() {
    return Array.from(this.downloads.queue, ([key, value]) => ({ key, value }));
  }

  formatLabel(download: Download): string {
    return formatLabel(download, catalogTypes(this.downloads.formats));
  }

  selectionChanged(checked: number) {
    this.selectedCount = checked;
  }

  toggleCollapsed() {
    this.collapsed = !this.collapsed;
    this.settings.set('metube_downloading_collapsed', this.collapsed ? 'true' : 'false');
  }

  downloadItemByKey(id: string) {
    this.downloads.startById([id]).subscribe((res) => this.report(res, 'Start download failed'));
  }

  startSelectedDownloads() {
    this.downloads
      .startByFilter('queue', (dl) => !!dl.checked)
      .subscribe((res) => this.report(res, 'Start download failed'));
  }

  private isQueued(id: string): boolean {
    return this.downloads.queue.get(id)?.status === 'queued';
  }

  /** Drops land only among waiting downloads, never above a running one. */
  readonly canDropAt = (index: number) => {
    const id = Array.from(this.downloads.queue.keys())[index];
    return id !== undefined && this.isQueued(id);
  };

  private queuedIds(): string[] {
    return Array.from(this.downloads.queue.keys()).filter((k) => this.isQueued(k));
  }

  drop(event: CdkDragDrop<unknown>) {
    if (event.previousIndex === event.currentIndex) {
      return;
    }
    const keys = Array.from(this.downloads.queue.keys());
    const id = keys[event.previousIndex];
    // The row the placeholder landed on; the sort predicate makes it a waiting one.
    const queued = this.queuedIds().filter((k) => k !== id);
    const onto = queued.indexOf(keys[event.currentIndex]);
    if (onto < 0) {
      return;
    }
    // Dragging down lands after that row, dragging up before it.
    queued.splice(event.currentIndex > event.previousIndex ? onto + 1 : onto, 0, id);
    this.move(id, queued, false);
  }

  /**
   * The handle has nothing to press; say how it works rather than do nothing.
   * Also on click: a screen reader in browse mode turns Enter into a click that
   * looks like a mouse one. Only screen readers hear the hint, and a drag ends
   * away from the handle, so it never clicks it.
   */
  announceHint() {
    // A live region reads only a change, so a second press flips a trailing
    // no-break space to make the text differ.
    this.moveAnnouncement = this.moveAnnouncement === REORDER_HINT
        ? REORDER_HINT + String.fromCharCode(0xa0)
        : REORDER_HINT;
  }

  /** Keyboard reordering on the drag handle: arrows move one place, Home and End to either end. */
  onHandleKey(event: KeyboardEvent, id: string) {
    if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      this.announceHint();
      return;
    }
    const queued = this.queuedIds();
    const from = queued.indexOf(id);
    const to = ({ ArrowUp: from - 1, ArrowDown: from + 1, Home: 0, End: queued.length - 1 } as Record<
      string,
      number
    >)[event.key];
    if (to === undefined) {
      return;
    }
    event.preventDefault();
    if (to < 0 || to >= queued.length || to === from) {
      return;
    }
    queued.splice(from, 1);
    queued.splice(to, 0, id);
    this.move(id, queued, true);
  }

  /**
   * Show the waiting downloads in `queued` order at once (every other row keeps
   * its place, as on the server), then ask the server. On a failure the old
   * order comes back; if the server refused the move it also sends the real
   * order to every client, which wins over this guess.
   */
  private move(id: string, queued: string[], keepFocus: boolean) {
    const before = this.queuedIds();
    this.downloads.setQueueOrder(queued);
    const index = queued.indexOf(id);
    const title = this.downloads.queue.get(id)?.title ?? 'Download';
    this.moveAnnouncement = `${title} moved to place ${index + 1} of ${queued.length}.`;
    if (keepFocus) {
      // The row's element is moved in the DOM, which drops focus from it.
      afterNextRender(() => this.focusHandle(id), { injector: this.injector });
    }
    this.downloads.move(id, index).subscribe((res) => {
      // Not actionError(): it is null for an error without a message.
      if ((res as { status?: string } | null)?.status === 'error') {
        this.downloads.setQueueOrder(before);
        this.moveAnnouncement = `Could not move ${title}.`;
      }
      this.report(res, 'Move failed');
    });
  }

  private focusHandle(id: string) {
    const handles = this.host.nativeElement.querySelectorAll<HTMLElement>('[data-drag-handle]');
    Array.from(handles)
      .find((el) => el.dataset['dragHandle'] === id)
      ?.focus();
  }

  delDownload(id: string) {
    this.cancel([id]);
  }

  delSelectedDownloads() {
    const ids: string[] = [];
    this.downloads.queue.forEach((dl, key) => {
      if (dl.checked) ids.push(key);
    });
    this.cancel(ids);
  }

  // Removing a queued download cancels it; there is no file to ask about.
  private cancel(ids: string[]) {
    this.downloads.delById('queue', ids).subscribe((res) => this.report(res, 'Delete failed'));
    this.cdr.markForCheck();
  }

  // 'preparing' (yt-dlp starting up) and 'postprocessing' (ffmpeg merging,
  // re-encoding or splitting once the bytes have landed) both have real work in
  // flight with no percentage to report, so the bar runs animated at full width
  // instead of showing a number that cannot move.
  isIndeterminate(download: Download): boolean {
    return download.status === 'preparing' || download.status === 'postprocessing';
  }

  liveCountdownSeconds(download: Download): number | null {
    const ts = download.live_release_timestamp;
    if (ts == null || download.status !== 'scheduled') {
      return null;
    }
    return Math.max(0, ts - Date.now() / 1000);
  }

  private syncLiveCountdownTimer() {
    const hasScheduled = Array.from(this.downloads.queue.values()).some(
      (download) => download.status === 'scheduled',
    );
    if (hasScheduled && !this.liveCountdownTimer) {
      this.liveCountdownTimer = setInterval(() => this.cdr.markForCheck(), 1000);
    } else if (!hasScheduled && this.liveCountdownTimer) {
      clearInterval(this.liveCountdownTimer);
      this.liveCountdownTimer = undefined;
    }
  }

  private report(res: unknown, fallbackMsg: string) {
    const error = actionError(res);
    if (error) {
      this.toasts.error(error || fallbackMsg);
    }
    this.cdr.markForCheck();
  }
}
