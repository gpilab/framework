import os
import unittest
from unittest.mock import Mock

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import numpy as np

from gpi import QtWidgets
from gpi_core.math.GPI.Interpolate_GPI import ExternalNode, Interpolate_GROUP


class TestInterpolate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def make_node(self, data, size, mode='linear'):
        node = ExternalNode.__new__(ExternalNode)
        node.dim_base_name = 'Dimension['
        node.ndim = 6
        widgets = [Interpolate_GROUP(str(i)) for i in range(6)]
        ports = {'in': data, 'size': size}
        node.getData = ports.__getitem__
        node.portEvents = lambda: {'in', 'size'}
        node.getVal = lambda name: (
            mode if name == 'interpolation-mode' else
            True if name == 'compute' else
            widgets[int(name[len(node.dim_base_name):-1])].get_val()
        )

        def set_attr(name, **kwargs):
            if name.startswith(node.dim_base_name) and 'quietval' in kwargs:
                widgets[int(name[len(node.dim_base_name):-1])].set_quietval(
                    kwargs['quietval'])

        node.setAttr = set_attr
        node.setData = Mock()
        return node, widgets

    def test_size_input_remains_exact_after_unchanged_factor_edit(self):
        data = np.zeros((300, 1, 1), dtype=np.float32)
        size = np.broadcast_to(np.float32(0), (1024, 96, 96))
        node, widgets = self.make_node(data, size)
        self.assertEqual(node.validate(), 0)
        widgets[0].db.curSpinBox.editingFinished.emit()
        self.assertEqual(tuple(w.get_val()['length'] for w in widgets[:3]),
                         (1024, 96, 96))

    def test_exact_size_is_used_by_compute(self):
        data = np.arange(300, dtype=np.float32).reshape(300, 1, 1)
        size = np.empty((1024, 3, 2))
        node, widgets = self.make_node(data, size, mode='slinear')
        self.assertEqual(node.validate(), 0)
        widgets[0].db.curSpinBox.editingFinished.emit()
        self.assertEqual(node.compute(), 0)
        result = node.setData.call_args.args[1]
        self.assertEqual(result.shape, size.shape)
        np.testing.assert_allclose(result[:, 0, 0],
                                   np.linspace(0, 299, 1024), atol=2e-5)

    def test_factor_edits_still_update_length(self):
        widget = Interpolate_GROUP('dimension')
        widget.set_val({'in_len': 300, 'length': 1024})
        widget.db.set_val(2.0)
        widget.db.curSpinBox.editingFinished.emit()
        self.assertEqual(widget.get_val()['length'], 600)
        widget.db.set_val(3.41333333)
        widget.db.curSpinBox.editingFinished.emit()
        self.assertEqual(widget.get_val()['length'], 1023)

    def test_size_with_more_dimensions_aligns_trailing_axes(self):
        node, widgets = self.make_node(np.zeros((3, 4)), np.zeros((2, 5, 6, 7)))
        self.assertEqual(node.validate(), 0)
        self.assertEqual(tuple(w.get_val()['length'] for w in widgets[:2]),
                         (6, 7))


if __name__ == '__main__':
    unittest.main()
