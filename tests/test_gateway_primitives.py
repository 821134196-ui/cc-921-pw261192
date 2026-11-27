"""有界队列与连接池原语测试。"""
import threading
import time
import unittest

from demo.gateway import BoundedBuffer, QueueFull, ConnectionPool, BufferClosed


class TestBoundedBuffer(unittest.TestCase):
    def test_capacity_rejects_when_full(self):
        buf = BoundedBuffer(2)
        buf.put_nowait(1)
        buf.put_nowait(2)
        with self.assertRaises(QueueFull):
            buf.put_nowait(3)

    def test_get_timeout(self):
        buf = BoundedBuffer(2)
        t0 = time.perf_counter()
        with self.assertRaises(TimeoutError):
            buf.get(timeout=0.05)
        self.assertLess(time.perf_counter() - t0, 0.5)

    def test_producer_consumer(self):
        buf = BoundedBuffer(4)
        out = []

        def consumer():
            for _ in range(100):
                out.append(buf.get())

        t = threading.Thread(target=consumer, daemon=True)
        t.start()
        for i in range(100):
            while True:
                try:
                    buf.put_nowait(i)
                    break
                except QueueFull:
                    time.sleep(0.001)
        t.join(timeout=2)
        self.assertEqual(out, list(range(100)))

    def test_resize_and_close(self):
        buf = BoundedBuffer(1)
        buf.put_nowait("x")
        with self.assertRaises(QueueFull):
            buf.put_nowait("y")
        buf.resize(2)
        buf.put_nowait("y")  # 扩容后可放入
        buf.close()
        with self.assertRaises(BufferClosed):
            buf.put_nowait("z")

    def test_blocked_getter_wakes_on_close(self):
        buf = BoundedBuffer(2)
        t0 = time.perf_counter()
        with self.assertRaises(BufferClosed):
            threading.Timer(0.05, buf.close).start()
            buf.get(timeout=2)
        self.assertLess(time.perf_counter() - t0, 1.0)


class TestConnectionPool(unittest.TestCase):
    def test_pool_blocks_at_size(self):
        pool = ConnectionPool(2, "127.0.0.1", 1)  # 不会真的连接，只测额度
        c1 = pool.acquire(0.1)
        c2 = pool.acquire(0.1)
        self.assertEqual(pool.stats()["active"], 2)
        with self.assertRaises(TimeoutError):
            pool.acquire(0.05)
        pool.release(c2)
        c3 = pool.acquire(0.1)  # 释放后立即可取
        self.assertEqual(pool.stats()["active"], 2)
        pool.release(c1)
        pool.release(c3)
        self.assertEqual(pool.stats()["active"], 0)
        self.assertEqual(pool.stats()["idle"], 2)
        pool.close()


if __name__ == "__main__":
    unittest.main()
